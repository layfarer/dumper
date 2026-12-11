# Terminal benchmark

A Python script that measures the performance of terminal emulators on macOS by running the same set of workloads inside each one. Supports Alacritty, Ghostty, Terminal.app, Rex and kitty. Every workload also has a variant that runs inside tmux, and one workload uses Neovim.

## Requirements

- macOS and [uv](https://docs.astral.sh/uv/). The script only uses the standard library, so there are no dependencies to install.
- The terminals you want to measure are installed in `/Applications`.
- Rex: Rex.app must already be running with Remote Control enabled in its settings.
- tmux and nvim must be in `PATH` to run the corresponding workloads. If they are missing, those tasks are skipped.

## Usage

```sh
uv run bench.py
    --terminals [alacritty|ghostty|terminal|rex|kitty]
    --tmux [off|only|both]
    [--tmux-conf ~/.config/tmux/tmux.conf]
    [--nvim-conf ~/.config/nvim]
```

Full examples:

```sh
# Compare all terminals with the real tmux and nvim configs
uv run bench.py --terminals alacritty,ghostty,kitty,rex --tmux both \
    --tmux-conf ~/.config/tmux/tmux.conf --nvim-conf

# Quick smoke test with smaller workloads
uv run bench.py --terminals ghostty,kitty --runs 3 --scale 0.5
```

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `--terminals` | all | Comma-separated list of terminals. |
| `--tmux` | `both` | `off` runs directly only, `only` runs inside tmux only, `both` runs both. |
| `--tmux-conf PATH` | minimal built-in config | Use your own tmux config instead of the built-in one. |
| `--nvim-conf [PATH]` | clean nvim | Run nvim with a real config. If PATH is omitted, `~/.config/nvim` is used. |
| `--tasks` | all | Select a subset of workloads. |
| `--runs` | 5 | Number of measured runs per terminal. |
| `--warmup` | 1 | Number of initial rounds that are discarded. |
| `--scale` | 1.0 | Multiplier for the workload size. |
| `--cols`, `--rows` | 120, 40 | Desired grid size. |
| `--rex-session` | none | Rex session, passed to `rex run -s`. |
| `--timeout` | 300 | Seconds to wait for a single terminal run before giving up. |
| `--json` | `results.json` | File where the raw samples are saved. |

## Workloads

| Task | Description |
| --- | --- |
| `ascii_lines` | Prints 100k lines of ASCII, like `cat` on a large log file. |
| `unicode_lines` | CJK, accented Vietnamese, box-drawing characters and symbols. |
| `sgr_colors` | Truecolor foreground and background changing constantly. |
| `small_writes` | 20k small unbuffered `write()` calls, like a build log. |
| `cursor_redraw` | Redraws the whole screen with cursor addressing on the alternate screen. |
| `nvim_scroll` | Neovim page-down through a large Rust file, with syntax highlighting and `:redraw` on every step. |
| `tmux_*` | The same tasks as above, run inside a tmux session. Skipped for Rex, which is already a multiplexer. |

## How it measures

The launcher opens each terminal and has it re-run this same script in `--inner` mode. The inner process runs each task and writes the results to a JSON file.

After each task, the script sends a cursor position query (`CSI 6 n`) and waits for the terminal to reply. A terminal only replies after it has parsed all earlier data, so the measured time includes parsing.

For tasks inside tmux this approach does not work, because tmux answers the query itself. Instead, the pane records a start timestamp, the session ends when the task finishes, and the outer process then syncs with the real terminal. The measured time covers the pane write, tmux parsing, tmux redraw and the terminal's own parsing.

Terminals are run interleaved, round by round, so thermal drift and background load affect all of them evenly.

## Notes for a fair comparison

- Keep the window visible and unobstructed. An occluded window may have its rendering throttled.
- Use the same font and font size in every terminal, and turn off blur and transparency.
- The results table prints the actual grid size of each terminal. If they differ, resize the windows to match. Rex does not let you set the size from the CLI.
- The `startup` column is not directly comparable, because each terminal is launched in a different way (`open`, AppleScript, the Rex CLI).
- With `--nvim-conf`, the measurement includes nvim startup time and every plugin or LSP that starts automatically for a `.rs` file. Do not compare it with a run that uses clean nvim.
- If your nvim config has an error and stops at "Press ENTER", the task hangs until `--timeout` expires.
- Rex: `rex run --wait` blocks until the inner process exits, so the launcher appears to hang while a round is running. Rex prints `block:<uuid>` when it creates the pane. This is normal.
- Results depend on your machine, your configs and the workloads. Treat this as a tool for measuring your own setup, not as a universal ranking.
