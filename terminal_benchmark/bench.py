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


def settle_size(
    want: tuple[int, int] | None, timeout: float = 6.0, stable_for: float = 0.5
) -> bool:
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
    blob = "".join(
        f"{i:06d} {samples[i % len(samples)]}\n" for i in range(count)
    ).encode()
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


TASKS: dict[str, Callable[[int, int, float], Prepared]] = {
    "ascii_lines": prep_ascii_lines,
    "unicode_lines": prep_unicode_lines,
    "sgr_colors": prep_sgr_colors,
    "small_writes": prep_small_writes,
    "cursor_redraw": prep_cursor_redraw,
}


def run_inner(
    out_path: str, scale: float, task_names: list[str], want: tuple[int, int] | None
) -> None:
    result: dict = {"t_start_ns": time.time_ns(), "tasks": {}, "error": None}
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    try:
        # cbreak disables echo and line buffering so the CSI 6 n reply is readable.
        tty.setcbreak(fd)
        result["size_ok"] = settle_size(want)
        size = os.get_terminal_size(1)
        cols, rows = size.columns, size.lines
        result["cols"], result["rows"] = cols, rows
        for name in task_names:
            # Preparation is not timed.
            prepared = TASKS[name](cols, rows, scale)
            sync()
            start = time.perf_counter_ns()
            prepared.run()
            sync()
            elapsed_ms = (time.perf_counter_ns() - start) / 1e6
            result["tasks"][name] = {"ms": elapsed_ms, "bytes": prepared.nbytes}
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
    """

    sets_size = True

    def __init__(
        self,
        app: str,
        extra_args: Callable[[int, int], list[str]],
        exec_flag: str = "-e",
    ) -> None:
        self.app = app
        self.extra_args = extra_args
        self.exec_flag = exec_flag

    def run(
        self, cmd: list[str], cols: int, rows: int, timeout: float, result_path: str
    ) -> None:
        argv = [
            "open", "-W", "-n", "-a", self.app, "--args",
            *self.extra_args(cols, rows), self.exec_flag, *cmd,
        ]  # fmt: skip
        proc = subprocess.Popen(argv)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise TimeoutError(
                f"{self.app} did not exit in {timeout}s, quit it manually"
            )


class MacTerminal:
    """Apple Terminal.app, driven through AppleScript (it has no CLI to run a command)."""

    sets_size = True

    def run(
        self, cmd: list[str], cols: int, rows: int, timeout: float, result_path: str
    ) -> None:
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

    BUNDLED_CLI = (
        "/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"
    )

    def __init__(self, session: str | None = None) -> None:
        self.session = session

    def run(
        self, cmd: list[str], cols: int, rows: int, timeout: float, result_path: str
    ) -> None:
        exe = shutil.which("rex") or (
            self.BUNDLED_CLI if Path(self.BUNDLED_CLI).exists() else None
        )
        if exe is None:
            raise FileNotFoundError(
                "rex CLI not found, start Rex.app or put `rex` on PATH"
            )
        argv = [exe, "run", "--wait", "--focus"]
        if self.session:
            argv += ["-s", self.session]
        argv += ["--", *cmd]
        subprocess.run(argv, timeout=timeout, check=True)


# Add a terminal by adding one line here. Use the same window size flags for fairness.
TERMINALS: dict[str, OpenApp | MacTerminal | RexCli] = {
    "alacritty": OpenApp(
        "Alacritty",
        lambda c, r: [
            "-o",
            f"window.dimensions.columns={c}",
            "-o",
            f"window.dimensions.lines={r}",
        ],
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
    print(f"{'metric':<16}" + "".join(f"{n:>{width}}" for n in names))
    for metric in metrics:
        medians = {
            n: statistics.median(samples[n][metric])
            for n in names
            if samples[n].get(metric)
        }
        best = min(medians, key=medians.get) if medians else None
        row = f"{metric:<16}"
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
    print(f"{'task':<16}" + "".join(f"{n:>{width}}" for n in names))
    for metric in metrics:
        if metric not in nbytes:
            continue
        rates = {
            n: nbytes[metric] / (statistics.median(samples[n][metric]) / 1000) / 1e6
            for n in names
            if samples[n].get(metric)
        }
        best = max(rates, key=rates.get) if rates else None
        row = f"{metric:<16}"
        for n in names:
            cell = (
                "n/a"
                if n not in rates
                else f"{rates[n]:.1f}" + ("*" if n == best else "")
            )
            row += f"{cell:>{width}}"
        print(row)
    print(
        "\nNote: startup is not comparable across launch methods (open, AppleScript, rex CLI)."
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Benchmark terminal emulators on macOS"
    )
    parser.add_argument("--terminals", default="alacritty,ghostty,terminal")
    parser.add_argument("--tasks", default=",".join(TASKS))
    parser.add_argument(
        "--runs", type=int, default=5, help="measured runs per terminal"
    )
    parser.add_argument(
        "--warmup", type=int, default=1, help="discarded rounds before measuring"
    )
    parser.add_argument(
        "--scale", type=float, default=1.0, help="multiplier for workload sizes"
    )
    parser.add_argument("--cols", type=int, default=120)
    parser.add_argument("--rows", type=int, default=40)
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument(
        "--cooldown", type=float, default=1.0, help="seconds between launches"
    )
    parser.add_argument(
        "--json", default="results.json", help="where to save raw samples"
    )
    parser.add_argument(
        "--rex-session", help="Rex session to open windows in (passed as -s)"
    )
    parser.add_argument("--inner", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--out", help=argparse.SUPPRESS)
    parser.add_argument("--want", help=argparse.SUPPRESS)
    args = parser.parse_args()

    task_names = [t for t in args.tasks.split(",") if t]
    unknown = [t for t in task_names if t not in TASKS]
    if unknown:
        sys.exit(f"unknown tasks: {unknown}, available: {list(TASKS)}")

    if args.inner:
        want = None
        if args.want:
            w, h = args.want.split("x")
            want = (int(w), int(h))
        run_inner(args.out, args.scale, task_names, want)
        return

    names = [n for n in args.terminals.split(",") if n]
    unknown = [n for n in names if n not in TERMINALS]
    if unknown:
        sys.exit(f"unknown terminals: {unknown}, available: {list(TERMINALS)}")

    rex = TERMINALS.get("rex")
    if isinstance(rex, RexCli):
        rex.session = args.rex_session

    tmp_dir = tempfile.mkdtemp(prefix="termbench-")
    samples: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    nbytes: dict[str, int] = {}
    sizes: dict[str, tuple[int, int]] = {}

    # Round-robin over terminals so thermal drift and background load hit everyone equally.
    for rnd in range(args.warmup + args.runs):
        warm = rnd < args.warmup
        label = "warmup" if warm else f"run {rnd - args.warmup + 1}/{args.runs}"
        for name in names:
            print(f"[{label}] {name} ...", flush=True)
            result_path = os.path.join(tmp_dir, f"{name}-{rnd}.json")
            cmd = [
                sys.executable, os.path.abspath(__file__), "--inner",
                "--out", result_path, "--scale", str(args.scale),
                "--tasks", ",".join(task_names),
            ]  # fmt: skip
            if TERMINALS[name].sets_size:
                cmd += ["--want", f"{args.cols}x{args.rows}"]
            t0 = time.time_ns()
            try:
                TERMINALS[name].run(
                    cmd, args.cols, args.rows, args.timeout, result_path
                )
                result = json.loads(Path(result_path).read_text())
            except Exception as exc:  # noqa: BLE001
                print(f"  failed: {exc!r}")
                continue
            if result["error"]:
                print(f"  inner error: {result['error']}")
                continue
            if not result.get("size_ok", True):
                print(
                    f"  warning: grid is {result['cols']}x{result['rows']}, wanted {args.cols}x{args.rows}"
                )
            if not warm:
                sizes[name] = (result["cols"], result["rows"])
                samples[name]["startup"].append((result["t_start_ns"] - t0) / 1e6)
                for task, metric in result["tasks"].items():
                    samples[name][task].append(metric["ms"])
                    nbytes[task] = metric["bytes"]
            time.sleep(args.cooldown)

    Path(args.json).write_text(json.dumps(samples, indent=2))
    report(names, samples, nbytes, ["startup", *task_names], sizes)
    print(f"\nRaw samples saved to {args.json}")


if __name__ == "__main__":
    main()
