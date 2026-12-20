"""Compare asset version contracts on a real no-device Host with each backend."""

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
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def serve_assets(root, backend, tool=None):
    home = root / "home"
    home.mkdir()
    web = root / "web"
    web.mkdir()
    shutil.copy2(ROOT / "panel/host.py", root)
    index = web / "index.html"
    js = web / "entry.js"
    css = web / "entry.css"
    linked = root / "linked.js"
    outside = root / "outside"
    outside.mkdir()
    fresh = outside / "newest.txt"
    index.write_text('<head><link href="entry.css"><script src="entry.js"></script></head>')
    js.write_text("import './nested.js';\nimport { x } from './nested.js';")
    css.touch()
    linked.touch()
    fresh.touch()
    t0, t1, t2 = 1_700_000_000, 1_700_000_010, 1_700_000_020
    for item in (index, js, css):
        os.utime(item, (t0, t0))
    os.utime(linked, (t1, t1))
    os.utime(fresh, (t2 + 10, t2 + 10))
    (web / "linked.js").symlink_to(linked)
    (web / "broken.js").symlink_to(web / "missing.js")
    (web / "ignored").symlink_to(outside, target_is_directory=True)
    if tool and backend == "rust":
        assert subprocess.check_output([tool, web], text=True).strip() == str(t1 * 1000)
        assert subprocess.check_output([tool, outside / "missing"], text=True).strip() == "0"

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = dict(os.environ, HOME=str(home))
    env.pop("CS80_WEB_BUILD_TOOL", None)
    if tool:
        env["CS80_WEB_BUILD_TOOL"] = str(tool)

    def get(path):
        with HTTP.open(f"http://127.0.0.1:{port}{path}", timeout=2) as response:
            return response.read().decode()

    with (root / "host.log").open("w") as log:
        started = time.monotonic()
        host = subprocess.Popen([sys.executable, "-u", root / "host.py", "--no-device",
                                 "--host", "127.0.0.1", "--port", str(port)],
                                env=env, stdout=log, stderr=log)
        try:
            deadline = started + 5
            while True:
                try:
                    assert json.loads(get("/api/health"))["pid"] == host.pid
                    break
                except OSError:
                    if host.poll() is not None or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.02)

            def check_version(version):
                assert json.loads(get("/api/status"))["build"] == version
                html = get("/")
                assert f'entry.css?v={version}"' in html and f'entry.js?v={version}"' in html
                assert f"from './nested.js?v={version}'" in get("/entry.js")

            first = str(t1 * 1000)
            second = str(t2 * 1000)
            check_version(first)
            latency = (time.monotonic() - started) * 1000
            os.utime(js, (t2, t2))
            check_version(first)
            time.sleep(2.05)
            check_version(second)
            rss = int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(host.pid)]))
            print(f"{backend}: Host startup and first contract check {latency:.0f} ms, RSS {rss / 1024:.1f} MiB")
        finally:
            host.terminate()
            host.wait(timeout=5)
    failure = "Using the Python asset version until restart"
    assert (failure in (root / "host.log").read_text()) == (backend == "fallback")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="cs80-web-build-") as tmp:
        root = Path(tmp)
        tool = root / "cs80-web-build"
        subprocess.run(["rustc", "--edition=2021", "-O", "-C", "strip=symbols",
                        ROOT / "panel/web_build.rs", "-o", tool], check=True)
        print(f"Optional Rust helper: {tool.stat().st_size / 1024:.0f} KiB")
        for backend, executable in (("python", None), ("rust", tool), ("fallback", root / "missing")):
            target = root / backend
            target.mkdir()
            serve_assets(target, backend, executable)
