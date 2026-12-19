"""Exercise cs80 commands with an isolated HOME, ports and renderer path."""

import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = Path(__file__).resolve().parents[2]
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def listen():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    return listener


def read(port, path):
    with HTTP.open(f"http://127.0.0.1:{port}{path}", timeout=2) as response:
        return response.read()


def prepare(directory):
    directory.mkdir()
    panel = directory / "panel"
    panel.mkdir()
    shutil.copy2(ROOT / "cs80", directory)
    for name in ("host.py", "launcher.py", "run.sh"):
        shutil.copy2(ROOT / "panel" / name, panel)
    (panel / "web").symlink_to(ROOT / "panel/web", target_is_directory=True)
    conf = directory / ".cs80_panel"
    conf.mkdir()
    shutil.copy2(ROOT / "renderer/test-clock.json", conf / "layout.json")
    env = dict(os.environ, HOME=str(directory), CS80_NOTIFY_DEMO="1")
    env.pop("CS80_WEB_BUILD_TOOL", None)
    env["no_proxy"] = "127.0.0.1"
    with listen() as host, listen() as preview:
        host_port = host.getsockname()[1]
        preview_port = preview.getsockname()[1]
    env.update(PORT=str(host_port), PREVIEW_PORT=str(preview_port))
    return env


def run_cli(directory, env, *args):
    return subprocess.run([directory / "cs80", *args], env=env, capture_output=True,
                          text=True, timeout=35)


def exercise(directory, binary):
    env = prepare(directory)
    host_port, preview_port = int(env["PORT"]), int(env["PREVIEW_PORT"])
    # Catch accidental sidecar execution while keeping the test hardware-free.
    marker = directory / "sidecar-ran"
    sidecar = directory / "panel/qdc1"

    def cli(*args, failure=None):
        result = run_cli(directory, env, *args)
        if failure:
            assert result.returncode and failure in result.stderr, result
        else:
            assert result.returncode == 0, result
        return result.stdout

    try:
        cli("start", "--no-device", "--chrome", failure="needs device mode")
        with listen() as busy:
            preserved = env["PORT"]
            env["PORT"] = str(busy.getsockname()[1])
            cli("start", "--no-device", failure="Host port")
            env["PORT"] = preserved
        cli("start", "--preview", failure="missing")
        assert "stopped" in cli("status")
        start = time.monotonic()
        output = cli("start", "--no-device")
        edit_ms = round((time.monotonic() - start) * 1000)
        assert "mode: edit" in output and "device: none" in output and "renderer: stopped" in output, output
        assert b'"noDevice": true, "previewPort": 0' in read(host_port, "/")
        assert json.loads(read(host_port, "/api/layout"))["layoutRevision"]
        assert not sidecar.exists()
        assert cli("start", "--no-device") == output
        cli("stop")

        sidecar.write_text('#!/bin/sh\ntouch "$HOME/sidecar-ran"\n', encoding="utf-8")
        sidecar.chmod(0o755)
        target = directory / "renderer/target/release/cs80-renderer"
        target.parent.mkdir(parents=True)
        target.symlink_to(binary)
        with listen() as busy:
            env["PREVIEW_PORT"] = str(busy.getsockname()[1])
            cli("start", "--preview", failure="preview port")
            env["PREVIEW_PORT"] = str(preview_port)
        start = time.monotonic()
        output = cli("start", "--preview")
        preview_ms = round((time.monotonic() - start) * 1000)
        assert "mode: preview" in output and "renderer: ready" in output and "device: none" in output, output
        assert f'"previewPort": {preview_port}'.encode() in read(host_port, "/")
        assert read(preview_port, "/preview.png").startswith(b"\x89PNG\r\n\x1a\n")
        health = json.loads(read(preview_port, "/health"))
        assert not health["push_enabled"] and health["frame"] == "ready"
        assert json.loads(read(host_port, "/api/health"))["push_age"] is None
        push = json.loads(read(host_port, "/api/push/status"))
        assert push["source"] is None and not push["ready"]
        assert not marker.exists()
        cli("start", "--no-device", failure="service is active")
        assert "mode: edit" in cli("restart", "--no-device")
        print(f"CLI smoke checks passed (edit {edit_ms} ms, preview {preview_ms} ms)")
    finally:
        cli("stop")


def pending_renderer(port):
    def terminate(_signal, _frame):
        print("pending renderer reached SIGTERM")
        raise SystemExit(0)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/health":
                payload = json.dumps({"pid": os.getpid(), "ok": True, "push_enabled": False,
                                      "frame": "pending"}).encode()
                self.send_response(200)
            else:
                assert self.path == "/preview.png"
                payload = b"pending"
                self.send_response(202)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    signal.signal(signal.SIGTERM, terminate)
    with HTTPServer(("127.0.0.1", port), Handler) as server:
        server.serve_forever()


def assert_port_available(port):
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", port))
        probe.listen()


def assert_process_gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return
    raise AssertionError(f"startup left process {pid} running")


def exercise_failed_start(directory, *, pending):
    with listen() as other_socket:
        other_port = other_socket.getsockname()[1]
        env = prepare(directory)
    state = directory / ".cs80_panel/run/services.json"
    renderer_log = directory / ".cs80_panel/log/renderer.log"
    renderer = directory / "renderer/target/release/cs80-renderer"
    renderer.parent.mkdir(parents=True)
    command = shlex.join([sys.executable, "-u", str(Path(__file__).resolve()),
                         "--pending-renderer", env["PREVIEW_PORT"]])
    # The Host state exists before the renderer starts, even if its own PID is never recorded.
    renderer.write_text(
        '#!/bin/sh\nIFS= read -r launch_state < "$HOME/.cs80_panel/run/services.json"\n'
        'printf "%s\\n" "$$" "$launch_state"\n'
        + (f"exec {command}\n" if pending else "exit 3\n"),
        encoding="utf-8",
    )
    renderer.chmod(0o755)

    other_home = directory / "unrelated"
    other_home.mkdir()
    other_host = subprocess.Popen(
        [sys.executable, "-u", directory / "panel/host.py", "--no-device",
         "--host", "127.0.0.1", "--port", str(other_port)],
        env=dict(env, HOME=str(other_home)), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                assert json.loads(read(other_port, "/api/health"))["pid"] == other_host.pid
                break
            except OSError:
                if other_host.poll() is not None or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

        started = time.monotonic()
        result = run_cli(directory, env, "start", "--preview")
        elapsed = time.monotonic() - started
        stderr = result.stderr.strip()
        preview_url = f"http://127.0.0.1:{env['PREVIEW_PORT']}"
        not_ready = f"cs80: renderer did not become ready on {preview_url}. See {renderer_log}"
        exited = f"cs80: renderer exited during startup. See {renderer_log}"
        assert result.returncode == 1, result
        assert stderr in ((not_ready,) if pending else (exited, not_ready)), result
        renderer_pid, state_at_launch, *requests = renderer_log.read_text(encoding="utf-8").splitlines()
        if pending:
            assert elapsed >= 15, f"renderer reported timeout after only {elapsed:.2f} s"
            assert any('"GET /preview.png HTTP/1.1" 202' in request for request in requests), "no pending PNG observed"
            assert "pending renderer reached SIGTERM" in requests
        assert not state.exists()
        assert not state.with_suffix(".tmp").exists()
        assert_process_gone(json.loads(state_at_launch)["host"]["pid"])
        assert_process_gone(int(renderer_pid))
        assert_port_available(int(env["PORT"]))
        assert_port_available(int(env["PREVIEW_PORT"]))
        assert other_host.poll() is None
        assert json.loads(read(other_port, "/api/health"))["pid"] == other_host.pid
        scenario = "persistent pending preview" if pending else "fast renderer exit"
        print(f"CLI rollback passed for {scenario}: {stderr.split('. See ', 1)[0]}")
    finally:
        other_host.terminate()
        other_host.wait(timeout=5)
        run_cli(directory, env, "stop").check_returncode()


if __name__ == "__main__":
    if sys.argv[1] == "--pending-renderer":
        pending_renderer(int(sys.argv[2]))
    else:
        with tempfile.TemporaryDirectory(prefix="cs80-launch-") as tmp:
            root = Path(tmp)
            exercise_failed_start(root / "fast-exit", pending=False)
            exercise_failed_start(root / "pending-preview", pending=True)
            exercise(root / "smoke", Path(sys.argv[1]).resolve(strict=True))
