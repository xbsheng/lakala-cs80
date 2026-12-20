"""Start and check the local CS80 services without changing system services."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

PANEL = Path(__file__).resolve().parent
RENDERER = PANEL.parent / "renderer/target/release/cs80-renderer"
HOME = Path.home() / ".cs80_panel"
RUN = HOME / "run"
LOG = HOME / "log"
STATE = RUN / "services.json"
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def port(name, default):
    value = os.environ.get(name, str(default))
    if not value.isascii() or not value.isdecimal() or not 1 <= int(value) <= 65535:
        raise RuntimeError(f"{name} must be a port in 1..65535")
    return int(value)


def url(port_number, path=""):
    return f"http://127.0.0.1:{port_number}{path}"


def health(port_number, path):
    try:
        with HTTP.open(url(port_number, path), timeout=0.5) as response:
            payload = json.load(response)
            return payload if isinstance(payload, dict) else {}
    except (OSError, ValueError):
        return {}


def process_identity(pid):
    ps = subprocess.run(["ps", "-p", str(pid), "-o", "state=", "-o", "lstart="],
                        capture_output=True, text=True)
    fields = ps.stdout.strip().split(maxsplit=1)
    return fields[1] if len(fields) == 2 and not fields[0].startswith("Z") else None


def alive(service):
    return service["identity"] == process_identity(service["pid"])


def service_health(name, service, mode):
    if name == "host":
        data = health(service["port"], "/api/health")
        expected = data.get("no_device") is (mode in ("edit", "preview"))
    else:
        data = health(service["port"], "/health")
        expected = data.get("push_enabled") is (mode == "push") and data.get("ok") is True
    return data if data.get("pid") == service["pid"] and expected else {}


def check_port(port_number, label):
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port_number))
        except OSError as exc:
            raise RuntimeError(f"{label} port {port_number} is unavailable: {exc.strerror}") from exc


def build_sidecar():
    if os.access(PANEL / "qdc1", os.X_OK):
        return
    darwin = sys.platform == "darwin"
    cc = "clang" if darwin else "cc"
    if not shutil.which(cc):
        raise RuntimeError(f"device mode requires panel/qdc1 or {cc} to build it")
    frameworks = ["-framework", "IOKit", "-framework", "CoreFoundation"] if darwin else []
    with (LOG / "qdc1-build.log").open("w") as log:
        result = subprocess.run([cc, "-O2", "-o", "qdc1", "qdc1.c", "lz4.c", *frameworks],
                                cwd=PANEL, stdout=log, stderr=subprocess.STDOUT)
    if result.returncode:
        raise RuntimeError(f"qdc1 build failed. See {log.name}")


def write_state(state):
    pending = STATE.with_suffix(".tmp")
    pending.write_text(json.dumps(state), encoding="utf-8")
    pending.replace(STATE)


def launch(name, args, port_number, state, children):
    log_path = LOG / f"{name}.log"
    with log_path.open("w") as log:
        child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log,
                                 stderr=subprocess.STDOUT, start_new_session=True)
    children.append(child)
    service = {"pid": child.pid, "port": port_number, "identity": process_identity(child.pid)}
    if not service["identity"]:
        raise RuntimeError(f"{name} exited during startup. See {log_path}")
    state[name] = service
    write_state(state)
    deadline = time.monotonic() + 15
    while child.poll() is None and time.monotonic() < deadline:
        data = service_health(name, service, state["mode"])
        if name == "host" and data:
            return
        if name == "renderer" and data:
            try:
                with HTTP.open(url(port_number, "/preview.png"), timeout=0.5) as response:
                    if response.status == 200 and response.read(8) == b"\x89PNG\r\n\x1a\n":
                        return
            except OSError:
                pass
        time.sleep(0.1)
    raise RuntimeError(f"{name} did not become ready on {url(port_number)}. See {log_path}")


def start(state, args):
    mode = "chrome" if args.chrome else "preview" if args.preview else "edit" if args.no_device else "push"
    host_port = port("PORT", 8787)
    needs_renderer = mode in ("preview", "push")
    preview_port = port("PREVIEW_PORT", 8788) if needs_renderer else 0 if mode == "edit" else 8788
    if needs_renderer and host_port == preview_port:
        raise RuntimeError("PORT and PREVIEW_PORT must differ")
    if any((RUN / f"{name}.pid").exists() for name in ("host", "renderer")) and not state:
        raise RuntimeError(f"legacy PID files in {RUN}. Stop the previous checkout's launcher before starting")
    if any(alive(state[name]) for name in ("host", "renderer") if name in state):
        same = (state.get("mode") == mode and state.get("host", {}).get("port") == host_port
                and (not needs_renderer or state.get("renderer", {}).get("port") == preview_port))
        names = ("host", "renderer") if needs_renderer else ("host",)
        if same and all(name in state and alive(state[name]) and service_health(name, state[name], mode)
                        for name in names):
            status(state)
            return mode
        raise RuntimeError("a local CS80 service is active. Use cs80 restart to change modes or recover")
    check_port(host_port, "Host")
    if needs_renderer:
        check_port(preview_port, "preview")
        if not os.access(RENDERER, os.X_OK):
            raise RuntimeError(f"missing {RENDERER}. Build it with cargo build --release in renderer/")
    if mode == "chrome" and subprocess.run(["sh", PANEL / "run.sh", "--check-browser"]).returncode:
        raise RuntimeError("Chrome mode requires Chrome or Edge")
    if mode in ("push", "chrome"):
        build_sidecar()

    state = {"mode": mode}
    host = [sys.executable, "-u", PANEL / "host.py", "--host", "127.0.0.1", "--port", str(host_port),
            "--preview-port", str(preview_port)]
    if mode in ("edit", "preview"):
        host.append("--no-device")
    children = []
    try:
        launch("host", host, host_port, state, children)
        if needs_renderer:
            renderer = [RENDERER, "--host", url(host_port), "--preview-port", str(preview_port),
                        "--preview-bind", "127.0.0.1", "--fps", os.environ.get("FPS", "10")]
            renderer += ["--push"] if mode == "push" else ["--notify-sound", "off"]
            launch("renderer", renderer, preview_port, state, children)
    except (Exception, KeyboardInterrupt):
        for child in reversed(children):
            child.terminate()
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        STATE.unlink(missing_ok=True)
        raise
    status(state)
    return mode


def status(state):
    if not state:
        print("CS80 local services are stopped")
        return
    print(f"mode: {state['mode']}")
    for name in ("host", "renderer"):
        service = state.get(name)
        if not service or not alive(service):
            print(f"{name}: stopped")
            continue
        data = service_health(name, service, state["mode"])
        port_number = service["port"]
        endpoint = "/" if name == "host" else "/preview.png"
        state_label = data.get("frame", "ready") if data else "unhealthy"
        print(f"{name}: {state_label} at {url(port_number, endpoint)} (PID {service['pid']})")
        if name == "host" and data:
            print(f"device: {data['device']}" + (" (USB disabled)" if data["no_device"] else ""))
            if not data["no_device"]:
                push = health(port_number, "/api/push/status")
                print(f"push: ready={push.get('ready')} source={push.get('source')} completed={push.get('completed')}")
        if name == "renderer":
            sample = subprocess.run(["ps", "-p", str(service["pid"]), "-o", "rss=", "-o", "pcpu="],
                                    capture_output=True, text=True).stdout.split()
            if len(sample) == 2:
                rss, cpu = sample
                print(f"renderer resources: RSS {int(rss) / 1024:.1f} MiB, CPU {cpu}%")


def stop(state):
    for name in ("renderer", "host"):
        service = state.get(name)
        if not service or not alive(service):
            continue
        try:
            os.kill(service["pid"], signal.SIGTERM)
            deadline = time.monotonic() + 5
            while alive(service) and time.monotonic() < deadline:
                time.sleep(0.1)
            if alive(service):
                os.kill(service["pid"], signal.SIGKILL)
        except ProcessLookupError:
            pass
        print(f"stopped {name}")
    STATE.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command")
    for command in ("start", "restart"):
        command_parser = sub.add_parser(command)
        command_parser.add_argument("--no-device", action="store_true", help="run only the editor")
        modes = command_parser.add_mutually_exclusive_group()
        modes.add_argument("--preview", action="store_true", help="editor and Rust preview without USB")
        modes.add_argument("--chrome", action="store_true", help="use Chrome/Edge to push to the device")
    sub.add_parser("stop")
    sub.add_parser("status")
    sub.add_parser("logs").add_argument("-f", action="store_true")
    args = parser.parse_args()
    if getattr(args, "chrome", False) and args.no_device:
        parser.error("--chrome needs device mode")
    RUN.mkdir(parents=True, exist_ok=True)
    LOG.mkdir(parents=True, exist_ok=True)
    if args.command == "logs":
        paths = [path for path in (LOG / "host.log", LOG / "renderer.log") if path.exists()]
        if paths:
            subprocess.run(["tail", "-n", "20", *(["-f"] if args.f else []), *paths], check=True)
        return
    with (RUN / "launcher.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}
        if args.command in ("stop", "restart"):
            stop(state)
            state = {}
        if args.command in ("start", "restart"):
            mode = start(state, args)
        elif args.command in (None, "status"):
            status(state)
            return
        else:
            return
    if mode == "chrome":
        os.environ["PORT"] = str(port("PORT", 8787))
        os.execvp("sh", ["sh", str(PANEL / "run.sh"), "--host-ready"])


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError) as exc:
        sys.exit(f"cs80: {exc}")
