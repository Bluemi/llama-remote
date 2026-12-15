#!/usr/bin/env python3
"""llama-remote - start VPN, a remote llama.cpp server and an ssh tunnel from one UI.

The script does NOT call a wrapper script on the remote host: it builds the
llama-server command directly from the config, runs it over ssh and keeps full
control over it (start / status / stop).

Config:  ~/.config/llama-remote/config.toml (created from config.example.toml
         on first run).
State:   ~/.local/state/llama-remote/<host>.json - used to keep track of
         running servers/tunnels across restarts of this tool.
"""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import signal
import sys
import time
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Footer, Header, Label, RichLog, Select, Static

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_DIR = Path(
    os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
) / "llama-remote"
CONFIG_PATH = Path(os.environ.get("LLAMA_REMOTE_CONFIG", CONFIG_DIR / "config.toml"))
STATE_DIR = (
    Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
    / "llama-remote"
)

SSH_BASE = ["ssh", "-o", "ConnectTimeout=8"]


def _find_example_config() -> Path | None:
    """Look for config.example.toml next to the project (repo root or package)."""
    candidates = [
        SCRIPT_DIR / "config.example.toml",
        SCRIPT_DIR.parent / "config.example.toml",
        SCRIPT_DIR.parent.parent / "config.example.toml",
        Path.cwd() / "config.example.toml",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


# Minimal fallback, used when no config.example.toml can be found (e.g. when
# this tool is installed as a standalone package without the repo files).
FALLBACK_CONFIG = """\
# Minimal llama-remote config - copy this file to config.toml and adapt it.

[vpn.myvpn]
command = ["your-vpn-command", "--with", "args"]
running_pattern = "your-vpn-process-pattern"

[hosts.myhost]
target = "user@myhost"
# vpn = "myvpn"
remote_dir = "~/apps/llama.cpp"
remote_port = 4444
local_port = 4444

[hosts.myhost.models.my-model]
label = "My Model"
args = [
    "./build/bin/llama-server",
    "-hf", "some/model:Q4_K_XL",
    "-ngl", "99",
]
"""


class ConfigError(Exception):
    pass


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #


@dataclass
class VpnProfile:
    key: str
    command: list[str]
    running_pattern: str | None = None
    stop_command: list[str] | None = None


@dataclass
class Model:
    key: str
    label: str
    args: list[str]
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class Host:
    key: str
    target: str
    remote_dir: str
    remote_port: int
    local_port: int
    log_file: str
    monitor_cmd: str
    tmux_session: str
    vpn: str | None
    models: dict[str, Model] = field(default_factory=dict)


@dataclass
class Config:
    vpns: dict[str, VpnProfile] = field(default_factory=dict)
    hosts: dict[str, Host] = field(default_factory=dict)


def _valid_port(value: object, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not (1 <= value <= 65535):
        raise ConfigError(f"{what} must be a port number (1-65535), got {value!r}")
    return value


def parse_config(raw: dict) -> Config:
    cfg = Config()

    for name, profile in (raw.get("vpn") or {}).items():
        command = profile.get("command")
        if not isinstance(command, list) or not all(isinstance(c, str) for c in command) or not command:
            raise ConfigError(f"vpn.{name}.command must be a non-empty list of strings")
        cfg.vpns[name] = VpnProfile(
            key=name,
            command=command,
            running_pattern=profile.get("running_pattern"),
            stop_command=profile.get("stop_command"),
        )

    hosts_raw = raw.get("hosts") or {}
    if not hosts_raw:
        raise ConfigError("no [hosts] defined")

    for host_name, host_raw in hosts_raw.items():
        target = host_raw.get("target")
        if not isinstance(target, str) or not target:
            raise ConfigError(f"hosts.{host_name}.target is required (e.g. \"user@host\")")
        remote_dir = host_raw.get("remote_dir")
        if not isinstance(remote_dir, str) or not remote_dir:
            raise ConfigError(f"hosts.{host_name}.remote_dir is required")

        vpn = host_raw.get("vpn")
        if vpn is not None and (not isinstance(vpn, str) or vpn not in cfg.vpns):
            raise ConfigError(f"hosts.{host_name}.vpn refers to unknown vpn profile {vpn!r}")

        host = Host(
            key=host_name,
            target=target,
            remote_dir=remote_dir,
            remote_port=_valid_port(host_raw.get("remote_port", 4444), f"hosts.{host_name}.remote_port"),
            local_port=_valid_port(host_raw.get("local_port", host_raw.get("remote_port", 4444)),
                               f"hosts.{host_name}.local_port"),
            log_file=host_raw.get("log_file") or f"/tmp/llama-remote-{host_name}.log",
            monitor_cmd=host_raw.get("monitor_cmd", "btop"),
            tmux_session=host_raw.get("tmux_session", "llama-monitor"),
            vpn=vpn,
        )

        for model_name, model_raw in (host_raw.get("models") or {}).items():
            args = model_raw.get("args")
            if not isinstance(args, list) or not all(isinstance(a, str) for a in args) or not args:
                raise ConfigError(f"hosts.{host_name}.models.{model_name}.args must be a non-empty list of strings")
            env = model_raw.get("env") or {}
            if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
                raise ConfigError(f"hosts.{host_name}.models.{model_name}.env must be a table of string pairs")
            host.models[model_name] = Model(
                key=model_name,
                label=model_raw.get("label") or model_name,
                args=args,
                env=env,
            )

        if not host.models:
            raise ConfigError(f"hosts.{host_name} has no [hosts.{host_name}.models] defined")

        cfg.hosts[host_name] = host

    return cfg


def load_config() -> Config:
    if not CONFIG_PATH.exists():
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        example = _find_example_config()
        if example is not None:
            shutil.copyfile(example, CONFIG_PATH)
        else:
            CONFIG_PATH.write_text(FALLBACK_CONFIG)
        print(
            f"error: no config found.\n"
            f"Created a default config at: {CONFIG_PATH}\n"
            f"Edit it (hosts, models, ports, vpn) and run llama-remote again.",
            file=sys.stderr,
        )
        sys.exit(1)

    try:
        raw = tomllib.loads(CONFIG_PATH.read_text())
    except tomllib.TOMLDecodeError as exc:
        sys.exit(f"error: invalid config {CONFIG_PATH}: {exc}")

    try:
        return parse_config(raw)
    except ConfigError as exc:
        sys.exit(f"error in {CONFIG_PATH}: {exc}")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #


def remote_path(path: str) -> str:
    """Quote a path for the remote shell; leave a leading ~ for remote expansion."""
    return path if path.startswith("~") else shlex.quote(path)


async def ssh(target: str, script: str, timeout: float = 25) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *SSH_BASE, target, script,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        return 124, "", "ssh timed out"
    return proc.returncode if proc.returncode is not None else 0, \
        out.decode(errors="replace"), err.decode(errors="replace")


async def run_local(args: list[str], timeout: float = 30) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        return 124, "", "command timed out"
    return proc.returncode if proc.returncode is not None else 0, \
        out.decode(errors="replace"), err.decode(errors="replace")


async def spawn_detached(args: list[str]) -> None:
    """Launch something (e.g. alacritty) without waiting for it."""
    await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )


# --------------------------------------------------------------------------- #
# app
# --------------------------------------------------------------------------- #


class LlamaRemoteApp(App):
    TITLE = "llama-remote"

    CSS = """
    #middle { height: 1fr; }
    #left {
        width: 36;
        padding: 0 1;
        border-right: solid $accent;
    }
    #right {
        width: 1fr;
        padding: 0 1;
    }
    .section { text-style: bold; margin-top: 1; }
    #status {
        height: auto;
        border: round $accent;
        padding: 0 1;
    }
    #buttons {
        grid-size: 2;
        grid-gutter: 0 1;
        height: auto;
        margin-top: 1;
    }
    #buttons Button {
        height: 1;
        border: none;
        background: $panel;
        color: $text;
    }
    #buttons Button.-success { color: $success; }
    #buttons Button.-error { color: $error; }
    #buttons Button.-warning { color: $warning; }
    #log {
        height: 1fr;
        min-height: 3;
        border: round $accent;
        margin-top: 1;
    }
    """

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("s", "start", "Start"),
        Binding("m", "monitor", "Monitor"),
        Binding("x", "stop_server", "Stop server"),
        Binding("t", "stop_tunnel", "Stop tunnel"),
        Binding("v", "stop_vpn", "Stop VPN"),
        Binding("o", "stop_all", "Stop all"),
        Binding("q", "quit_keep", "Quit"),
        Binding("Q", "quit_stop", "Quit + stop"),
    ]

    def __init__(self, config: Config) -> None:
        super().__init__()
        self.config = config
        self.tunnels: dict[str, asyncio.subprocess.Process] = {}
        self._states: dict[str, dict] = {}
        self._ui_messages: list[str] = []
        self._server_log = ""
        self._busy = False
        self._polling = False

    # ----- layout ----- #

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="middle"):
            with Vertical(id="left"):
                yield Label("Host", classes="section")
                yield Select([], id="host-select", prompt="select host")
                yield Label("Model", classes="section")
                yield Select([], id="model-select", prompt="select model")
            with Vertical(id="right"):
                yield Static("loading…", id="status")
                with Vertical(id="buttons"):
                    yield Button("Start (s)", id="btn-start", variant="success")
                    yield Button("Open Monitor (m)", id="btn-monitor")
                    yield Button("Stop Server (x)", id="btn-stop-server", variant="error")
                    yield Button("Stop Tunnel (t)", id="btn-stop-tunnel", variant="error")
                    yield Button("Stop VPN (v)", id="btn-stop-vpn", variant="error")
                    yield Button("Stop All (o)", id="btn-stop-all", variant="error")
                    yield Button("Quit (q)", id="btn-quit")
                    yield Button("Quit + Stop All (Q)", id="btn-quit-stop", variant="warning")
                yield RichLog(id="log", markup=False, highlight=False)
        yield Footer()

    async def on_mount(self) -> None:
        self.load_states()
        host_select = self.query_one("#host-select", Select)
        host_select.set_options([(name, name) for name in self.config.hosts])
        if self.config.hosts:
            host_select.value = next(iter(self.config.hosts))
        self.populate_models()
        self.set_interval(3.0, self.poll)
        await self.poll()

    # ----- selection ----- #

    def selected_host(self) -> Host | None:
        value = self.query_one("#host-select", Select).value
        return self.config.hosts.get(value) if isinstance(value, str) else None

    def selected_model(self) -> Model | None:
        host = self.selected_host()
        if host is None:
            return None
        value = self.query_one("#model-select", Select).value
        return host.models.get(value) if isinstance(value, str) else None

    def populate_models(self) -> None:
        host = self.selected_host()
        model_select = self.query_one("#model-select", Select)
        model_select.set_options([])
        if host is None:
            return
        model_select.set_options([(m.label, key) for key, m in host.models.items()])
        # preselect the model of a possibly running session
        state = self._states.get(host.key) or {}
        pre = state.get("model")
        if pre in host.models:
            model_select.value = pre
        elif host.models:
            model_select.value = next(iter(host.models))

    @on(Select.Changed, "#host-select")
    async def host_changed(self) -> None:
        self.populate_models()
        self._server_log = ""
        await self.poll()

    # ----- state files ----- #

    def state_file(self, host_key: str) -> Path:
        return STATE_DIR / f"{host_key}.json"

    def load_states(self) -> None:
        self._states = {}
        if STATE_DIR.is_dir():
            for path in STATE_DIR.glob("*.json"):
                try:
                    self._states[path.stem] = json.loads(path.read_text())
                except (json.JSONDecodeError, OSError):
                    continue

    def save_state(self, host_key: str, data: dict) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.state_file(host_key).write_text(json.dumps(data, indent=2))

    def del_state(self, host_key: str) -> None:
        self.state_file(host_key).unlink(missing_ok=True)

    # ----- ui log ----- #

    def ui(self, message: str) -> None:
        self._ui_messages.append(f"{time.strftime('%H:%M:%S')}  {message}")
        self._render_log()

    def _render_log(self) -> None:
        log_widget = self.query_one("#log", RichLog)
        log_widget.clear()
        for message in self._ui_messages[-8:]:
            log_widget.write(message)
        if self._server_log:
            log_widget.write("─" * 60 + " remote llama-server log " + "─" * 20)
            for line in self._server_log.splitlines()[-40:]:
                log_widget.write(line)

    # ----- vpn ----- #

    async def vpn_running(self, vpn: VpnProfile) -> bool:
        if not vpn.running_pattern:
            return True  # cannot detect -> assume up
        rc, _, _ = await run_local(["pgrep", "-f", vpn.running_pattern], timeout=5)
        return rc == 0

    async def open_vpn_window(self, vpn: VpnProfile) -> None:
        cmd = " ".join(shlex.quote(os.path.expanduser(part)) for part in vpn.command)
        inner = (
            f"{cmd}; rc=$?; echo; "
            f"echo '--- VPN process exited (code $rc) ---'; "
            f"read -n 1 -r -p 'press any key to close this window'"
        )
        await spawn_detached([
            "alacritty", "--title", f"llama-remote-vpn ({vpn.key})",
            "-e", "bash", "-lc", inner,
        ])

    async def wait_vpn(self, vpn: VpnProfile, timeout: int = 120) -> bool:
        for _ in range(timeout // 2):
            await asyncio.sleep(2)
            if await self.vpn_running(vpn):
                return True
        return False

    # ----- server ----- #

    def build_start_script(self, host: Host, model: Model) -> str:
        args = list(model.args)
        if "--port" not in args:
            args += ["--host", "127.0.0.1", "--port", str(host.remote_port)]
        parts: list[str] = []
        if model.env:
            parts.append("env")
            parts += [f"{key}={value}" for key, value in model.env.items()]
        parts += args
        return (
            f"cd {remote_path(host.remote_dir)} || exit 41; "
            f"nohup {' '.join(shlex.quote(part) for part in parts)} "
            f">> {remote_path(host.log_file)} 2>&1 </dev/null & echo $!"
        )

    async def remote_pid_alive(self, host: Host, pid: int) -> bool:
        rc, _, _ = await ssh(host.target, f"kill -0 {pid} 2>/dev/null", timeout=12)
        return rc == 0

    async def kill_remote(self, host: Host, pid: int) -> None:
        await ssh(
            host.target,
            f"kill {pid} 2>/dev/null; sleep 1; "
            f"kill -0 {pid} 2>/dev/null && kill -9 {pid} 2>/dev/null; true",
            timeout=20,
        )

    async def check_server(self, host: Host, state: dict) -> tuple[str, str | None]:
        pid = int(state["remote_pid"])
        port = state.get("remote_port", host.remote_port)
        log_file = state.get("log_file", host.log_file)
        script = (
            f"if kill -0 {pid} 2>/dev/null; then "
            f"if curl -sf -m 2 'http://127.0.0.1:{port}/health' >/dev/null 2>&1; then "
            f"echo READY; else echo LOADING; fi; "
            f"else echo DEAD; fi; "
            f"echo '===LOG==='; tail -n 60 {remote_path(log_file)} 2>/dev/null"
        )
        rc, out, _ = await ssh(host.target, script, timeout=15)
        if rc != 0:
            return "unreachable", None
        lines = out.splitlines()
        status = lines[0].strip() if lines else "unknown"
        log_text = out.split("===LOG===", 1)[1].lstrip("\n") if "===LOG===" in out else ""
        return status, log_text

    # ----- tunnel ----- #

    async def start_tunnel(self, host: Host) -> asyncio.subprocess.Process | None:
        await self.stop_tunnel(host, quiet=True)
        proc = await asyncio.create_subprocess_exec(
            *SSH_BASE, "-N",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-L", f"{host.local_port}:127.0.0.1:{host.remote_port}",
            host.target,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.sleep(0.5)
        if proc.returncode is not None:
            err = ""
            if proc.stderr:
                err = (await proc.stderr.read()).decode(errors="replace").strip()
            self.ui(f"tunnel to {host.key} failed: {err or f'exit {proc.returncode}'}")
            return None
        self.tunnels[host.key] = proc
        self.ui(f"tunnel up: localhost:{host.local_port} -> {host.key}:{host.remote_port}")
        return proc

    def tunnel_state(self, host: Host, state: dict | None) -> str:
        proc = self.tunnels.get(host.key)
        if proc is not None:
            return "up" if proc.returncode is None else "down"
        pid = (state or {}).get("tunnel_pid")
        if pid:
            try:
                os.kill(int(pid), 0)
                return "up"
            except (ProcessLookupError, ValueError, TypeError):
                return "down"
        return "none"

    async def stop_tunnel(self, host: Host, quiet: bool = False) -> None:
        state = self._states.get(host.key) or {}
        proc = self.tunnels.pop(host.key, None)
        stopped = False
        if proc is not None:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 5)
                except TimeoutError:
                    proc.kill()
            stopped = True
        else:
            pid = state.get("tunnel_pid")
            if pid:
                try:
                    os.kill(int(pid), signal.SIGTERM)
                    stopped = True
                except (ProcessLookupError, ValueError, TypeError):
                    pass
        if stopped and not quiet:
            self.ui(f"tunnel to {host.key} stopped")
        elif not quiet:
            self.ui(f"no tunnel running for {host.key}")
        # drop tunnel_pid from state
        if host.key in self._states and self._states[host.key].pop("tunnel_pid", None):
            if self._states[host.key]:
                self.save_state(host.key, self._states[host.key])
            else:
                self._states.pop(host.key, None)
                self.del_state(host.key)

    # ----- actions ----- #

    @on(Button.Pressed, "#btn-start")
    async def action_start(self) -> None:
        host = self.selected_host()
        model = self.selected_model()
        if host is None or model is None:
            self.ui("select a host and a model first")
            return
        if self._busy:
            self.ui("already busy, please wait")
            return
        self._busy = True
        try:
            state = self._states.get(host.key)
            if state and state.get("remote_pid"):
                if await self.remote_pid_alive(host, int(state["remote_pid"])):
                    self.ui(f"a server is already running on {host.key} - stopping it first")
                    await self.kill_remote(host, int(state["remote_pid"]))
                self._states.pop(host.key, None)
                self.del_state(host.key)

            if host.vpn:
                vpn = self.config.vpns.get(host.vpn)
                if vpn is None:
                    self.ui(f"error: vpn profile '{host.vpn}' is not defined")
                    return
                if not await self.vpn_running(vpn):
                    self.ui(f"VPN '{vpn.key}' is not running - opening a VPN window, enter your token there")
                    await self.open_vpn_window(vpn)
                    self.ui("waiting for the VPN to come up (max 2 minutes)…")
                    if not await self.wait_vpn(vpn):
                        self.ui("VPN did not come up - aborting")
                        return
                    self.ui("VPN is up")

            self.ui(f"starting '{model.label}' on {host.key} …")
            rc, out, err = await ssh(host.target, self.build_start_script(host, model))
            pid_text = out.strip().splitlines()[-1] if out.strip() else ""
            if rc != 0 or not pid_text.isdigit():
                detail = (err.strip() or out.strip() or f"ssh exit code {rc}").splitlines()
                self.ui(f"failed to start server on {host.key}: {detail[-1] if detail else 'unknown error'}")
                return
            pid = int(pid_text)
            self.ui(f"server starting on {host.key} (remote pid {pid})")

            proc = await self.start_tunnel(host)
            self.save_state(host.key, {
                "host": host.key,
                "target": host.target,
                "model": model.key,
                "remote_pid": pid,
                "remote_port": host.remote_port,
                "local_port": host.local_port,
                "log_file": host.log_file,
                "vpn": host.vpn,
                "tunnel_pid": proc.pid if proc else None,
                "started": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
            self._states[host.key] = json.loads(self.state_file(host.key).read_text())
            self._server_log = ""
        finally:
            self._busy = False
        await self.poll()

    @on(Button.Pressed, "#btn-monitor")
    async def action_monitor(self) -> None:
        host = self.selected_host()
        if host is None:
            self.ui("select a host first")
            return
        if host.vpn:
            vpn = self.config.vpns.get(host.vpn)
            if vpn and not await self.vpn_running(vpn):
                self.ui(f"warning: VPN '{host.vpn}' is not running - ssh may fail")
        tmux_cmd = f"tmux new -As {shlex.quote(host.tmux_session)}"
        if host.monitor_cmd:
            tmux_cmd += f" {host.monitor_cmd}"
        await spawn_detached([
            "alacritty", "--title", f"monitor {host.key}",
            "-e", "ssh", "-t", host.target, tmux_cmd,
        ])
        self.ui(f"opened monitor window for {host.key} (tmux session '{host.tmux_session}')")

    @on(Button.Pressed, "#btn-stop-server")
    async def action_stop_server(self) -> None:
        host = self.selected_host()
        if host is None:
            return
        state = self._states.get(host.key)
        if not state or not state.get("remote_pid"):
            self.ui(f"no server session recorded for {host.key}")
            return
        self.ui(f"stopping llama-server on {host.key} (pid {state['remote_pid']}) …")
        await self.kill_remote(host, int(state["remote_pid"]))
        self._states.pop(host.key, None)
        self.del_state(host.key)
        self._server_log = ""
        self.ui(f"server on {host.key} stopped")
        await self.poll()

    @on(Button.Pressed, "#btn-stop-tunnel")
    async def action_stop_tunnel(self) -> None:
        host = self.selected_host()
        if host is None:
            return
        await self.stop_tunnel(host)
        await self.poll()

    @on(Button.Pressed, "#btn-stop-vpn")
    async def action_stop_vpn(self) -> None:
        host = self.selected_host()
        if host is None:
            return
        if not host.vpn:
            self.ui(f"no vpn configured for {host.key}")
            return
        vpn = self.config.vpns.get(host.vpn)
        if vpn is None:
            self.ui(f"error: vpn profile '{host.vpn}' is not defined")
            return
        if not await self.vpn_running(vpn):
            self.ui(f"VPN '{vpn.key}' is not running")
            return
        cmd = vpn.stop_command or (
            ["sudo", "pkill", "-f", vpn.running_pattern] if vpn.running_pattern else None
        )
        if not cmd:
            self.ui(f"cannot stop VPN '{vpn.key}': no running_pattern/stop_command configured")
            return
        expanded = [os.path.expanduser(part) for part in cmd]
        if cmd[0] == "sudo":
            rc, _, _ = await run_local(["sudo", "-n", "true"], timeout=5)
            if rc == 0:
                rc, out, err = await run_local(expanded, timeout=15)
                if rc == 0:
                    self.ui(f"VPN '{vpn.key}' stopped")
                else:
                    self.ui(f"failed to stop VPN: {(err.strip() or out.strip())}")
                return
        # needs a sudo password -> do it in an alacritty window
        inner = " ".join(shlex.quote(part) for part in expanded) + \
            "; read -n 1 -r -p 'press any key to close this window'"
        await spawn_detached([
            "alacritty", "--title", f"stop vpn ({vpn.key})",
            "-e", "bash", "-lc", inner,
        ])
        self.ui(f"opened a window to stop VPN '{vpn.key}' (sudo password may be required)")

    @on(Button.Pressed, "#btn-stop-all")
    async def action_stop_all(self) -> None:
        host = self.selected_host()
        if host is None:
            return
        await self.action_stop_server()
        await self.stop_tunnel(host)
        await self.action_stop_vpn()
        await self.poll()

    @on(Button.Pressed, "#btn-quit")
    async def action_quit_keep(self) -> None:
        self.exit()

    @on(Button.Pressed, "#btn-quit-stop")
    async def action_quit_stop(self) -> None:
        await self.action_stop_all()
        self.exit()

    # ----- polling ----- #

    async def poll(self) -> None:
        if self._polling:
            return
        self._polling = True
        try:
            await self._poll()
        finally:
            self._polling = False

    async def _poll(self) -> None:
        host = self.selected_host()
        if host is None:
            return
        state = self._states.get(host.key)

        server_line = "server:  -"
        if state and state.get("remote_pid"):
            status, log_text = await self.check_server(host, state)
            model_key = state.get("model", "?")
            model_label = host.models[model_key].label if model_key in host.models else model_key
            if status == "READY":
                server_line = f"server:  READY  ({model_label}, pid {state['remote_pid']})"
            elif status == "LOADING":
                server_line = f"server:  loading model…  ({model_label}, pid {state['remote_pid']})"
            elif status == "DEAD":
                server_line = "server:  exited"
                self.ui(f"server on {host.key} exited")
                self._states.pop(host.key, None)
                self.del_state(host.key)
                state = None
            else:
                server_line = f"server:  {status}"
            if log_text is not None:
                self._server_log = log_text

        tunnel = self.tunnel_state(host, state)
        tunnel_line = {
            "up": f"tunnel:  up  (localhost:{host.local_port} -> {host.key}:{host.remote_port})",
            "down": "tunnel:  down",
            "none": "tunnel:  -",
        }[tunnel]

        vpn_line = ""
        if host.vpn:
            vpn = self.config.vpns.get(host.vpn)
            running = await self.vpn_running(vpn) if vpn else False
            vpn_line = f"vpn:     {'running' if running else 'STOPPED'}  (profile '{host.vpn}')"

        text = f"host:    {host.key}  ({host.target})\n{server_line}\n{tunnel_line}"
        if vpn_line:
            text += f"\n{vpn_line}"
        self.query_one("#status", Static).update(text)
        self._render_log()


# --------------------------------------------------------------------------- #


def main() -> None:
    config = load_config()
    app = LlamaRemoteApp(config)
    app.run()


if __name__ == "__main__":
    main()