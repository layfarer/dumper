#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Benchmark terminal emulators on macOS by running identical workloads inside each one.

How it works:
  * The launcher opens a terminal and tells it to run this same script with --inner.
  * The inner process runs every task, times it, and writes the result to a JSON file.
  * After each task the inner process sends a cursor position query (CSI 6 n) and waits
    for the reply. The reply can only arrive after the terminal parsed all earlier bytes,
    so the timing includes parsing, not just writing into the pty buffer.

Every task also runs inside tmux (tmux_<task>), because tmux sits between the terminal and
the program in a daily workflow. tmux does not forward the cursor position query to the real
terminal, so for tmux runs the inner process waits for tmux to exit and syncs afterwards.
There is also an nvim_scroll task that scrolls a large Rust file in Neovim with forced redraws.
By default nvim runs clean (-u NONE). Pass --nvim-conf [PATH] to run it with a real config
(~/.config/nvim when no PATH is given).
Rex is already a multiplexer, so it skips the tmux_ variants.

Usage:
  uv run bench.py
  uv run bench.py --runs 10 --scale 2 --terminals alacritty,ghostty
"""

from __future__ import annotations

import argparse
import json
import os
import random
import select
import shlex
import shutil
import statistics
import subprocess
import sys
import tempfile
import termios
import time
import tty
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

CHUNK = 64 * 1024


# --------------------------------------------------------------------------- #
# Inner side: runs inside the terminal under test
# --------------------------------------------------------------------------- #


def write_all(data: bytes | memoryview) -> None:
    """Write everything to stdout, handling partial writes."""
    view = memoryview(data)
    while view:
        written = os.write(1, view)
        view = view[written:]


def write_chunked(blob: bytes) -> None:
    view = memoryview(blob)
    for start in range(0, len(blob), CHUNK):
        write_all(view[start : start + CHUNK])


def sync(timeout: float = 60.0) -> None:
    """Block until the terminal has parsed everything written so far."""
    termios.tcflush(0, termios.TCIFLUSH)
    write_all(b"\x1b[6n")
    deadline = time.monotonic() + timeout
    reply = b""
    while not reply.endswith(b"R"):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("terminal did not answer the cursor position query")
        ready, _, _ = select.select([0], [], [], left)
        if ready:
            reply += os.read(0, 64)


TMUX_PREFIX = "tmux_"
TASK_NEEDS = {"nvim_scroll": "nvim"}
NVIM_CONFIG: str | None = None  # set from --nvim-conf, None means a clean nvim (-u NONE)


class Skip(Exception):
    """Raised when a task cannot run on this machine (missing binary and so on)."""


def need(binary: str) -> str:
    path = shutil.which(binary)
    if path is None:
        raise Skip(f"{binary} not found in PATH")
    return path


def settle_size(want: tuple[int, int] | None, timeout: float = 6.0, stable_for: float = 0.5) -> bool:
    """Wait until the window grid stops changing, and reaches `want` when one is given.

    Some terminals (Ghostty) create the window small and resize it right after the command
    starts, so reading the size immediately would give a wrong, too small grid.
    Returns True when the final size matches `want` (or when no size was requested).
    """
    deadline = time.monotonic() + timeout
    last = os.get_terminal_size(1)
    last_change = time.monotonic()
    while time.monotonic() < deadline:
        time.sleep(0.05)
        current = os.get_terminal_size(1)
        if current != last:
            last, last_change = current, time.monotonic()
        stable = time.monotonic() - last_change >= stable_for
        if stable and (want is None or (current.columns, current.lines) == want):
            return True
    return want is None


@dataclass
class Prepared:
    run: Callable[[], None]
    nbytes: int


def prep_ascii_lines(cols: int, rows: int, scale: float) -> Prepared:
    """Plain ASCII scrolling, like `cat big.log`."""
    count = int(100_000 * scale)
    text = "The quick brown fox jumps over the lazy dog. " * 3
    body = text[: min(100, cols - 10)]
    blob = "".join(f"{i:07d} {body}\n" for i in range(count)).encode()
    return Prepared(lambda: write_chunked(blob), len(blob))


def prep_unicode_lines(cols: int, rows: int, scale: float) -> Prepared:
    """Wide CJK, accents, box drawing and symbols."""
    count = int(50_000 * scale)
    samples = [
        "日本語のテキストをここに表示します │ ├── └── ░▒▓█",
        "Ünïcödé häs dïäcrïtïcs — café, naïve, jalapeño, Zürich",
        "Tiếng Việt có dấu: chào mừng bạn đến với buổi benchmark",
        "Box: ┌──────┬──────┐ │ cell │ cell │ └──────┴──────┘",
        "Symbols: → ← ↑ ↓ ✓ ✗ λ π Σ ∞ ≈ ≠ ≤ ≥ ½ ¾",
    ]
    blob = "".join(f"{i:06d} {samples[i % len(samples)]}\n" for i in range(count)).encode()
    return Prepared(lambda: write_chunked(blob), len(blob))


def prep_sgr_colors(cols: int, rows: int, scale: float) -> Prepared:
    """Truecolor foreground and background changes on every few cells."""
    rng = random.Random(42)
    count = int(30_000 * scale)
    lines = []
    for _ in range(count):
        parts = []
        for _ in range(20):
            r, g, b = rng.randrange(256), rng.randrange(256), rng.randrange(256)
            parts.append(f"\x1b[38;2;{r};{g};{b}m\x1b[48;2;{b};{r};{g}m test ")
        lines.append("".join(parts) + "\x1b[0m\n")
    blob = "".join(lines).encode()
    return Prepared(lambda: write_chunked(blob), len(blob))


def prep_small_writes(cols: int, rows: int, scale: float) -> Prepared:
    """Many tiny write() calls, like a chatty build log with no buffering."""
    count = int(20_000 * scale)
    lines = [
        f"[{i:06d}] INFO compiling crate-{i % 97} v0.{i % 13}.{i % 7}\n".encode()
        for i in range(count)
    ]

    def run() -> None:
        for line in lines:
            write_all(line)

    return Prepared(run, sum(len(line) for line in lines))


def prep_cursor_redraw(cols: int, rows: int, scale: float) -> Prepared:
    """Full-screen redraws with cursor addressing on the alternate screen (vim/htop style)."""
    frame_count = int(300 * scale)
    rng = random.Random(7)
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    frames = []
    for frame in range(frame_count):
        out = []
        for row in range(1, rows + 1):
            color = 16 + (frame + row) % 216
            body = "".join(rng.choices(alphabet, k=cols - 1))
            out.append(f"\x1b[{row};1H\x1b[38;5;{color}m{body}")
        frames.append("".join(out).encode())

    def run() -> None:
        write_all(b"\x1b[?1049h\x1b[?25l")
        for frame in frames:
            write_all(frame)
        sync()
        write_all(b"\x1b[0m\x1b[?25h\x1b[?1049l")

    return Prepared(run, sum(len(f) for f in frames))


NVIM_SNIPPET = """use std::collections::HashMap;

/// Counts how often each word appears in a text.
pub fn count_words(text: &str) -> HashMap<String, usize> {
    let mut counts = HashMap::new();
    for word in text.split_whitespace() {
        *counts.entry(word.to_lowercase()).or_insert(0) += 1;
    }
    counts
}

#[derive(Debug, Clone, PartialEq)]
pub enum Token {
    Number(f64),
    Ident(String),
    Plus,
    Minus,
}

"""

# Raw string on purpose: Lua turns \\ into a single backslash for the Vimscript <C-f> key.
NVIM_LUA = r"""
local uv = vim.uv or vim.loop
local steps = __STEPS__
local count = 0
local timer = uv.new_timer()
timer:start(0, 1, vim.schedule_wrap(function()
  count = count + 1
  if vim.fn.line('w$') >= vim.fn.line('$') then
    vim.cmd('normal! gg')
  else
    vim.cmd('execute "normal! \\<C-f>"')
  end
  vim.cmd('redraw')
  if count >= steps then
    timer:stop()
    vim.cmd('qa!')
  end
end))
"""


def default_nvim_config() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "nvim"


def nvim_config_env() -> dict[str, str] | None:
    """Environment that makes nvim load the config directory given by --nvim-conf."""
    assert NVIM_CONFIG is not None
    config_dir = Path(NVIM_CONFIG).expanduser()
    if not config_dir.is_dir():
        raise Skip(f"no nvim config found in {config_dir}")
    if config_dir.resolve() == default_nvim_config().resolve():
        return None
    # nvim always reads <XDG_CONFIG_HOME>/nvim, so link the given directory into a temp home.
    link_home = Path(tempfile.gettempdir()) / "termbench-nvim" / "xdg"
    link_home.mkdir(parents=True, exist_ok=True)
    link = link_home / "nvim"
    link.unlink(missing_ok=True)
    link.symlink_to(config_dir.resolve())
    return {**os.environ, "XDG_CONFIG_HOME": str(link_home)}


def prep_nvim_scroll(cols: int, rows: int, scale: float) -> Prepared:
    """Neovim page-down scrolling with syntax highlighting and a forced redraw every step."""
    nvim = need("nvim")
    work = Path(tempfile.gettempdir()) / "termbench-nvim"
    work.mkdir(exist_ok=True)
    source = work / "big.rs"
    if not source.exists():
        source.write_text(NVIM_SNIPPET * 800)
    lua = work / "scroll.lua"
    lua.write_text(NVIM_LUA.replace("__STEPS__", str(int(400 * scale))))
    env = None
    if NVIM_CONFIG is not None:
        # Use the real config, so plugins, statusline and highlighting come from the user.
        env = nvim_config_env()
        argv = [nvim, "-n", "-i", "NONE", "-c", f"luafile {lua}", str(source)]
    else:
        argv = [
            nvim, "-u", "NONE", "-i", "NONE", "-n", "--noplugin",
            "-c", "filetype on", "-c", "syntax on", "-c", "filetype detect",
            "-c", "set number", "-c", f"luafile {lua}", str(source),
        ]  # fmt: skip

    def run() -> None:
        subprocess.run(argv, check=False, env=env)

    return Prepared(run, 0)


TASKS: dict[str, Callable[[int, int, float], Prepared]] = {
    "ascii_lines": prep_ascii_lines,
    "unicode_lines": prep_unicode_lines,
    "sgr_colors": prep_sgr_colors,
    "small_writes": prep_small_writes,
    "cursor_redraw": prep_cursor_redraw,
    "nvim_scroll": prep_nvim_scroll,
}

DEFAULT_TMUX_CONF = """set -g default-terminal "screen-256color"
set -ga terminal-features ",*:RGB"
set -sg escape-time 0
set -g history-limit 10000
"""


def run_direct(name: str, cols: int, rows: int, scale: float) -> tuple[float, int]:
    """Run one task straight on the terminal and return (elapsed ms, bytes written)."""
    prepared = TASKS[name](cols, rows, scale)  # preparation is not timed
    sync()
    start = time.perf_counter_ns()
    prepared.run()
    sync()
    return (time.perf_counter_ns() - start) / 1e6, prepared.nbytes


def tmux_conf_path(user_conf: str | None, workdir: str) -> str:
    if user_conf:
        return user_conf
    path = Path(workdir) / "tmux.conf"
    path.write_text(DEFAULT_TMUX_CONF)
    return str(path)


def run_in_tmux(base: str, scale: float, conf: str, workdir: str) -> tuple[float, int]:
    """Run one task in a fresh tmux session attached to the real terminal.

    The pane process prepares the data, stamps its start time, runs the task and exits.
    When the session ends we sync with the REAL terminal, so the measured span covers
    pane write -> tmux parse -> tmux redraw -> terminal parse.
    """
    tmux = need("tmux")
    if base in TASK_NEEDS:
        need(TASK_NEEDS[base])
    if base == "nvim_scroll" and NVIM_CONFIG is not None:
        nvim_config_env()  # fail early with a clear message instead of inside the pane
    meta = Path(workdir) / f"pane-{base}.json"
    meta.unlink(missing_ok=True)
    sock = f"termbench-{os.getpid()}"
    pane_args = [
        sys.executable, os.path.abspath(__file__), "--pane", base,
        "--scale", str(scale), "--meta", str(meta),
    ]  # fmt: skip
    if NVIM_CONFIG is not None:
        pane_args += ["--nvim-conf", NVIM_CONFIG]
    pane_cmd = shlex.join(pane_args)
    returncode = -1
    try:
        sync()
        returncode = subprocess.run([tmux, "-L", sock, "-f", conf, "new-session", pane_cmd]).returncode
        sync()
        t_end = time.monotonic_ns()
    finally:
        subprocess.run([tmux, "-L", sock, "kill-server"], capture_output=True)
    if not meta.exists():
        raise Skip(f"tmux run failed (exit {returncode})")
    info = json.loads(meta.read_text())
    return (t_end - info["t_start_ns"]) / 1e6, info["bytes"]


def run_pane(base: str, scale: float, meta_path: str) -> None:
    """Entry point of the process that runs inside the tmux pane."""
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        size = os.get_terminal_size(1)
        prepared = TASKS[base](size.columns, size.lines, scale)
        sync()
        t_start = time.monotonic_ns()
        prepared.run()
        sync()  # answered by tmux itself, so tmux has parsed all output before we exit
        Path(meta_path).write_text(json.dumps({"t_start_ns": t_start, "bytes": prepared.nbytes}))
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def run_inner(
    out_path: str,
    scale: float,
    task_names: list[str],
    want: tuple[int, int] | None,
    tmux_conf: str | None,
) -> None:
    result: dict = {"t_start_ns": time.time_ns(), "tasks": {}, "skipped": {}, "error": None}
    workdir = os.path.dirname(out_path)
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        # cbreak disables echo and line buffering so the CSI 6 n reply is readable.
        tty.setcbreak(fd)
        result["size_ok"] = settle_size(want)
        size = os.get_terminal_size(1)
        cols, rows = size.columns, size.lines
        result["cols"], result["rows"] = cols, rows
        conf: str | None = None
        for name in task_names:
            try:
                if name.startswith(TMUX_PREFIX):
                    conf = conf or tmux_conf_path(tmux_conf, workdir)
                    ms, nbytes = run_in_tmux(name.removeprefix(TMUX_PREFIX), scale, conf, workdir)
                else:
                    ms, nbytes = run_direct(name, cols, rows, scale)
            except Skip as exc:
                result["skipped"][name] = str(exc)
                continue
            result["tasks"][name] = {"ms": ms, "bytes": nbytes}
            # Clear screen and scrollback so every task starts from the same state.
            write_all(b"\x1b[0m\x1b[2J\x1b[3J\x1b[H")
            sync()
    except Exception as exc:  # noqa: BLE001
        result["error"] = repr(exc)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        tmp_path = out_path + ".tmp"
        Path(tmp_path).write_text(json.dumps(result))
        os.replace(tmp_path, out_path)


# --------------------------------------------------------------------------- #
# Launcher side: opens each terminal and collects results
# --------------------------------------------------------------------------- #


class OpenApp:
    """Terminal started through LaunchServices: `open -W -n -a App --args ... -e cmd`.

    The app must quit by itself when the command exits. Alacritty does this by default.
    exec_flag is None for terminals that take the program as plain trailing arguments (kitty).
    """

    sets_size = True
    runs_tmux = True

    def __init__(
        self,
        app: str,
        extra_args: Callable[[int, int], list[str]],
        exec_flag: str | None = "-e",
    ) -> None:
        self.app = app
        self.extra_args = extra_args
        self.exec_flag = exec_flag

    def run(self, cmd: list[str], cols: int, rows: int, timeout: float, result_path: str) -> None:
        argv = [
            "open", "-W", "-n", "-a", self.app, "--args",
            *self.extra_args(cols, rows), *([self.exec_flag] if self.exec_flag else []), *cmd,
        ]  # fmt: skip
        proc = subprocess.Popen(argv)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise TimeoutError(f"{self.app} did not exit in {timeout}s, quit it manually")
        if proc.returncode != 0:
            raise RuntimeError(f"open exited with {proc.returncode}, is {self.app} installed?")


class MacTerminal:
    """Apple Terminal.app, driven through AppleScript (it has no CLI to run a command)."""

    sets_size = True
    runs_tmux = True

    def run(self, cmd: list[str], cols: int, rows: int, timeout: float, result_path: str) -> None:
        shell_cmd = shlex.join(cmd) + "; exit"
        escaped = shell_cmd.replace("\\", "\\\\").replace('"', '\\"')
        script = f"""
        tell application "Terminal"
            activate
            set t to do script ""
            set number of columns of t to {cols}
            set number of rows of t to {rows}
            do script "{escaped}" in t
            return id of (first window whose tabs contains t)
        end tell
        """
        out = subprocess.run(
            ["osascript", "-e", script], capture_output=True, text=True, check=True
        )
        window_id = out.stdout.strip()
        deadline = time.monotonic() + timeout
        while not Path(result_path).exists():
            if time.monotonic() > deadline:
                raise TimeoutError("Terminal.app did not finish in time")
            time.sleep(0.05)
        time.sleep(0.2)
        close = f"""
        tell application "Terminal"
            try
                close (first window whose id is {window_id}) saving no
            end try
        end tell
        """
        subprocess.run(["osascript", "-e", close], capture_output=True)


class RexCli:
    """Rex by Superlogical. It is a multiplexer app, so there is no `-e` flag to start a command.

    Instead we ask the running Rex app for a new window through its CLI:
    `rex run --wait --focus -- cmd` opens a window, runs cmd and blocks until it exits.
    Requirements: Rex.app is already running and Remote Control is on in its settings.
    The window size comes from the Rex app itself, --cols and --rows are ignored.
    """

    sets_size = False
    runs_tmux = False  # Rex is already a multiplexer, tmux on top of it is not a real workflow

    BUNDLED_CLI = "/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"

    def __init__(self, session: str | None = None) -> None:
        self.session = session

    def run(self, cmd: list[str], cols: int, rows: int, timeout: float, result_path: str) -> None:
        exe = shutil.which("rex") or (self.BUNDLED_CLI if Path(self.BUNDLED_CLI).exists() else None)
        if exe is None:
            raise FileNotFoundError("rex CLI not found, start Rex.app or put `rex` on PATH")
        argv = [exe, "run", "--wait", "--focus"]
        if self.session:
            argv += ["-s", self.session]
        argv += ["--", *cmd]
        subprocess.run(argv, timeout=timeout, check=True)


# Add a terminal by adding one line here. Use the same window size flags for fairness.
TERMINALS: dict[str, OpenApp | MacTerminal | RexCli] = {
    "alacritty": OpenApp(
        "Alacritty",
        lambda c, r: ["-o", f"window.dimensions.columns={c}", "-o", f"window.dimensions.lines={r}"],
    ),
    "ghostty": OpenApp(
        "Ghostty",
        lambda c, r: [
            f"--window-width={c}",
            f"--window-height={r}",
            "--window-save-state=never",
            "--confirm-close-surface=false",
            "--quit-after-last-window-closed=true",
        ],
    ),
    "terminal": MacTerminal(),
    "rex": RexCli(),
    "kitty": OpenApp(
        "kitty",
        lambda c, r: [
            "-o", "remember_window_size=no",
            "-o", f"initial_window_width={c}c",
            "-o", f"initial_window_height={r}c",
            "-o", "confirm_os_window_close=0",
            "-o", "macos_quit_when_last_window_closed=yes",
        ],  # fmt: skip
        exec_flag=None,
    ),
}


def report(
    names: list[str],
    samples: dict,
    nbytes: dict[str, int],
    metrics: list[str],
    sizes: dict[str, tuple[int, int]],
) -> None:
    width = 20
    print("\nGrid size seen by each terminal (cols x rows):")
    for n in names:
        if n in sizes:
            print(f"  {n}: {sizes[n][0]}x{sizes[n][1]}")
    if len(set(sizes.values())) > 1:
        print("  WARNING: sizes differ, resize the windows so the comparison is fair.")
    print("\nMedian ms (± stdev), lower is better, * = best")
    print(f"{'metric':<20}" + "".join(f"{n:>{width}}" for n in names))
    for metric in metrics:
        medians = {n: statistics.median(samples[n][metric]) for n in names if samples[n].get(metric)}
        best = min(medians, key=medians.get) if medians else None
        row = f"{metric:<20}"
        for n in names:
            values = samples[n].get(metric)
            if not values:
                row += f"{'n/a':>{width}}"
                continue
            stdev = statistics.stdev(values) if len(values) > 1 else 0.0
            cell = f"{medians[n]:.1f} ±{stdev:.1f}" + ("*" if n == best else "")
            row += f"{cell:>{width}}"
        print(row)

    print("\nThroughput in MB/s (median), higher is better, * = best")
    print(f"{'task':<20}" + "".join(f"{n:>{width}}" for n in names))
    for metric in metrics:
        if metric not in nbytes:
            continue
        rates = {
            n: nbytes[metric] / (statistics.median(samples[n][metric]) / 1000) / 1e6
            for n in names
            if samples[n].get(metric)
        }
        best = max(rates, key=rates.get) if rates else None
        row = f"{metric:<20}"
        for n in names:
            cell = "n/a" if n not in rates else f"{rates[n]:.1f}" + ("*" if n == best else "")
            row += f"{cell:>{width}}"
        print(row)
    pairs = [m for m in metrics if m.startswith(TMUX_PREFIX) and m.removeprefix(TMUX_PREFIX) in metrics]
    if pairs:
        print("\nSlowdown inside tmux (tmux median / direct median), lower is better")
        print(f"{'task':<20}" + "".join(f"{n:>{width}}" for n in names))
        for m in pairs:
            base = m.removeprefix(TMUX_PREFIX)
            row = f"{base:<20}"
            for n in names:
                direct, wrapped = samples[n].get(base), samples[n].get(m)
                cell = "n/a"
                if direct and wrapped:
                    cell = f"{statistics.median(wrapped) / statistics.median(direct):.2f}x"
                row += f"{cell:>{width}}"
            print(row)
    print("\nNote: startup is not comparable across launch methods (open, AppleScript, rex CLI).")


def main() -> None:
    global NVIM_CONFIG
    parser = argparse.ArgumentParser(description="Benchmark terminal emulators on macOS")
    parser.add_argument("--terminals", default=",".join(TERMINALS), help="comma separated, default all")
    parser.add_argument("--tasks", default=",".join(TASKS))
    parser.add_argument("--runs", type=int, default=5, help="measured runs per terminal")
    parser.add_argument("--warmup", type=int, default=1, help="discarded rounds before measuring")
    parser.add_argument("--scale", type=float, default=1.0, help="multiplier for workload sizes")
    parser.add_argument("--cols", type=int, default=120)
    parser.add_argument("--rows", type=int, default=40)
    parser.add_argument("--timeout", type=float, default=300.0)
    parser.add_argument(
        "--tmux", choices=["off", "both", "only"], default="both",
        help="run every task directly, inside tmux, or both",
    )  # fmt: skip
    parser.add_argument(
        "--nvim-conf", nargs="?", const=str(default_nvim_config()), default=None, metavar="PATH",
        help="run nvim with a real config (default ~/.config/nvim) instead of a clean nvim",
    )  # fmt: skip
    parser.add_argument("--tmux-conf", help="tmux config to use instead of a minimal built-in one")
    parser.add_argument("--cooldown", type=float, default=1.0, help="seconds between launches")
    parser.add_argument("--json", default="results.json", help="where to save raw samples")
    parser.add_argument("--rex-session", help="Rex session to open windows in (passed as -s)")
    parser.add_argument("--inner", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--out", help=argparse.SUPPRESS)
    parser.add_argument("--want", help=argparse.SUPPRESS)
    parser.add_argument("--pane", help=argparse.SUPPRESS)
    parser.add_argument("--meta", help=argparse.SUPPRESS)
    args = parser.parse_args()
    NVIM_CONFIG = args.nvim_conf

    if args.pane:
        run_pane(args.pane, args.scale, args.meta)
        return

    task_names = [t for t in args.tasks.split(",") if t]
    unknown = [t for t in task_names if t.removeprefix(TMUX_PREFIX) not in TASKS]
    if unknown:
        sys.exit(f"unknown tasks: {unknown}, available: {list(TASKS)}")

    if args.inner:
        want = None
        if args.want:
            w, h = args.want.split("x")
            want = (int(w), int(h))
        run_inner(args.out, args.scale, task_names, want, args.tmux_conf)
        return

    base_tasks = [t.removeprefix(TMUX_PREFIX) for t in task_names]
    direct_jobs = [] if args.tmux == "only" else base_tasks
    tmux_jobs = [] if args.tmux == "off" else [TMUX_PREFIX + t for t in base_tasks]
    jobs = direct_jobs + tmux_jobs

    names = [n for n in args.terminals.split(",") if n]
    unknown = [n for n in names if n not in TERMINALS]
    if unknown:
        sys.exit(f"unknown terminals: {unknown}, available: {list(TERMINALS)}")

    rex = TERMINALS.get("rex")
    if isinstance(rex, RexCli):
        rex.session = args.rex_session

    jobs_for = {
        n: direct_jobs + (tmux_jobs if getattr(TERMINALS[n], "runs_tmux", True) else [])
        for n in names
    }
    for n in names:
        if tmux_jobs and not getattr(TERMINALS[n], "runs_tmux", True):
            print(f"{n}: tmux_ tasks skipped, it is already a multiplexer")

    tmp_dir = tempfile.mkdtemp(prefix="termbench-")
    samples: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    nbytes: dict[str, int] = {}
    sizes: dict[str, tuple[int, int]] = {}
    skipped: set[tuple[str, str]] = set()
    active = list(names)  # terminals that failed before ever producing a result are dropped
    worked: set[str] = set()

    # Round-robin over terminals so thermal drift and background load hit everyone equally.
    for rnd in range(args.warmup + args.runs):
        warm = rnd < args.warmup
        label = "warmup" if warm else f"run {rnd - args.warmup + 1}/{args.runs}"
        for name in list(active):
            if not jobs_for[name]:
                print(f"[{label}] {name}: nothing to run with these options")
                continue
            print(f"[{label}] {name} ...", flush=True)
            result_path = os.path.join(tmp_dir, f"{name}-{rnd}.json")
            cmd = [
                sys.executable, os.path.abspath(__file__), "--inner",
                "--out", result_path, "--scale", str(args.scale),
                "--tasks", ",".join(jobs_for[name]),
            ]  # fmt: skip
            if args.nvim_conf is not None:
                cmd += ["--nvim-conf", args.nvim_conf]
            if args.tmux_conf:
                cmd += ["--tmux-conf", args.tmux_conf]
            if TERMINALS[name].sets_size:
                cmd += ["--want", f"{args.cols}x{args.rows}"]
            t0 = time.time_ns()
            try:
                TERMINALS[name].run(cmd, args.cols, args.rows, args.timeout, result_path)
                result = json.loads(Path(result_path).read_text())
            except Exception as exc:  # noqa: BLE001
                print(f"  failed: {exc!r}")
                if name not in worked:
                    print(f"  dropping {name}, fix it and run again")
                    active.remove(name)
                continue
            if result["error"]:
                print(f"  inner error: {result['error']}")
                continue
            worked.add(name)
            for task, reason in result.get("skipped", {}).items():
                if (name, task) not in skipped:
                    skipped.add((name, task))
                    print(f"  skipped {task}: {reason}")
            if not result.get("size_ok", True):
                print(f"  warning: grid is {result['cols']}x{result['rows']}, wanted {args.cols}x{args.rows}")
            if not warm:
                sizes[name] = (result["cols"], result["rows"])
                samples[name]["startup"].append((result["t_start_ns"] - t0) / 1e6)
                for task, metric in result["tasks"].items():
                    samples[name][task].append(metric["ms"])
                    if metric["bytes"]:
                        nbytes[task] = metric["bytes"]
            time.sleep(args.cooldown)

    Path(args.json).write_text(json.dumps(samples, indent=2))
    print(f"\nnvim mode: {'config ' + args.nvim_conf if args.nvim_conf is not None else 'clean (-u NONE)'}")
    report(names, samples, nbytes, ["startup", *jobs], sizes)
    print(f"\nRaw samples saved to {args.json}")


if __name__ == "__main__":
    main()
