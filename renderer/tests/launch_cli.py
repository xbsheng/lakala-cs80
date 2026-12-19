"""Exercise cs80 commands with an isolated HOME, ports and renderer path."""

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[2]


def listen():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    return listener


def read(port, path):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2) as response:
        return response.read()


def exercise(directory, binary):
    panel = directory / "panel"
    panel.mkdir()
    shutil.copy2(ROOT / "cs80", directory)
    for name in ("host.py", "launcher.py", "run.sh"):
        shutil.copy2(ROOT / "panel" / name, panel)
    (panel / "web").symlink_to(ROOT / "panel/web", target_is_directory=True)
    # Catch accidental sidecar execution while keeping the test hardware-free.
    marker = directory / "sidecar-ran"
    sidecar = panel / "qdc1"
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

    def cli(*args, failure=None):
        result = subprocess.run([directory / "cs80", *args], env=env, capture_output=True,
                                text=True, timeout=25)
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
        target.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
        target.chmod(0o755)
        cli("start", "--preview", failure="renderer did not become ready")
        assert "stopped" in cli("status"), "Host must roll back after renderer startup fails"
        target.unlink()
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


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="cs80-launch-") as tmp:
        exercise(Path(tmp), Path(sys.argv[1]).resolve(strict=True))
