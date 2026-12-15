# AGENTS.md — llama-remote

Terminal UI (Textual) that starts a VPN (optional), a remote llama.cpp server
and an ssh tunnel in one command. Planned to move to a standalone repo — keep
the directory self-contained.

## Commands

```sh
uv sync                        # creates .venv (also installs ruff via dev group)
uv run llama-remote            # run the tool (console script entrypoint)
uv run ruff check src          # lint — must stay clean
./install.sh                   # symlinks .venv/bin/llama-remote into ~/.local/bin (exits 1 if link exists)
```

There is no test suite. For UI changes, a headless smoke test via
`App.run_test()` + `pilot` (click buttons, `export_screenshot()`) catches
layout/API regressions; verify layout at 80x24 (buttons must not clip).

## Structure

- Single module: `src/llama_remote/__init__.py` (~800 lines, config parsing +
  Textual app). Hatchling src-layout requires a *package* dir — a bare
  `src/llama_remote.py` fails to build.
- No wrapper script runs on remote hosts: the llama-server command is built
  from config (`args`/`env`), started over ssh with `nohup ... & echo $!`
  (remote PID recorded), readiness via `/health`, stopped via remote `kill`.
- Config: `~/.config/llama-remote/config.toml` (XDG_CONFIG_HOME; override with
  `$LLAMA_REMOTE_CONFIG`). First run copies `config.example.toml` (looked up
  relative to the module, then cwd; `FALLBACK_CONFIG` if nowhere) there,
  prints an error and exits 1.
- State: `~/.local/state/llama-remote/<host>.json` (remote pid, tunnel pid,
  ports) so servers/tunnels survive tool restarts and can be stopped later.
- Interactive things (VPN token prompt, sudo for VPN stop) run in separate
  alacritty windows, never in the TUI. VPN liveness = `pgrep -f
  running_pattern`.

## Privacy (public repo)

- Never commit real hostnames, usernames, IPs or VPN details. `config.example.toml`
  must stay generic (`myhost`, `myvpn`, ...); the real config lives outside the
  repo in `~/.config/`. Grep for private host aliases before committing.

## Textual 8 API quirks (verified the hard way)

- `Select.Changed` (not `Select.changed`); `set_options()` (no
  `clear_options`/`add_options`); placeholder option appears in `_options`.
- CSS: `display: grid` is gone — `grid-size` alone on a container is enough.
- `height: auto` does not work on Vertical containers (they fill instead);
  don't rely on it for shrink-to-fit layouts.