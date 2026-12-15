# llama-remote

One command to do it all: connect the VPN (if needed), start a llama.cpp
server on a remote host and open an ssh tunnel to your localhost - with a
small terminal UI to pick models, monitor the GPU and stop everything again.

The llama-server command is built directly from the config and run over ssh
(no wrapper script on the remote host), so the tool has full control over it.

## Requirements

- [uv](https://docs.astral.sh/uv/) (creates and manages the venv)
- `ssh` access to the remote hosts (key based auth recommended)
- `alacritty` (for the VPN window and the monitor window)
- `tmux` on the remote hosts (for the monitor window)

## Install

```sh
uv sync          # creates .venv and installs the dependencies
./install.sh     # symlinks .venv/bin/llama-remote into ~/.local/bin
```

Or run it without installing: `uv run llama-remote`.

## Config

The config lives at `~/.config/llama-remote/config.toml` (respecting
`XDG_CONFIG_HOME`; override with `$LLAMA_REMOTE_CONFIG`). On the first run
there is no config yet - the tool copies `config.example.toml` there, prints
an error and exits. Edit it (hosts, models, ports, VPN profile) and run again.

See `config.example.toml` for a commented reference.

## Usage

The UI shows a host/model selector, the status (server / tunnel / VPN) and a
tail of the remote llama-server log.

| Key / Button        | Action                                              |
| ------------------- | --------------------------------------------------- |
| `s` / Start         | start VPN (if configured & needed) + server + tunnel |
| `m` / Open Monitor  | open alacritty with `ssh -t <host> tmux new -As <session> <monitor_cmd>` (default `btop`) |
| `x` / Stop Server   | stop the remote llama-server                        |
| `t` / Stop Tunnel   | stop the ssh tunnel                                 |
| `v` / Stop VPN      | stop the VPN (may open an alacritty window for sudo)|
| `o` / Stop All      | stop server + tunnel + VPN of the selected host     |
| `q` / Quit          | quit the UI, leave server/tunnel/VPN running        |
| `Q` / Quit + Stop   | stop everything of the selected host, then quit     |

Notes:

- If the selected host needs a VPN and it is not running, an alacritty window
  is opened for the VPN command - enter your token there. The script waits
  until the VPN is up and then continues.
- If you quit with `q`, everything keeps running. State is stored in
  `~/.local/state/llama-remote/`, so the next start of `llama-remote` still
  knows about the running server/tunnel and can stop them.
- The llama-server listens on `127.0.0.1` on the remote host and is only
  reachable through the tunnel (`http://localhost:<local_port>`).
- Readiness is detected via the llama-server `/health` endpoint.

## Development

```sh
uv sync                # includes the dev group (ruff)
uv run ruff check src  # lint
```