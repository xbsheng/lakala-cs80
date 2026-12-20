"""Loopback performance fixture. Run with python3 renderer/tests/render_perf.py BINARY."""

import argparse
from collections import defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import URLError
from urllib.request import urlopen

CACHE_COUNTERS = ("data_cache_entries", "preview_cache_pages", "preview_cache_bytes")


class LoopbackServer(ThreadingHTTPServer):
    def __init__(self, address, handler=None):
        super().__init__(address, handler or Host)
        self.fixture_errors = []

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        if isinstance(error, (BrokenPipeError, ConnectionResetError)):
            return
        self.fixture_errors.append(error)
        super().handle_error(request, client_address)


class Host(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def log_message(self, *_):
        pass

    def reply(self, value):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path == "/api/layout":
            self.reply(self.server.layout)
        elif self.path == "/api/data/system":
            self.reply({"cpu": 0.35, "mem": 4, "memTotal": 16, "host": "Fixture", "fetchedAt": 1})
        else:
            self.reply({"items": [], "fetchedAt": 1})

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        server = self.server
        submitting = self.path in ("/api/frame", "/api/patch")
        assert submitting or self.path == "/api/push/claim", self.path
        wait_seq = self.headers.get("X-CS80-Wait-Ack")
        if wait_seq is not None:
            assert not submitting
            with server.state_lock:
                delay = server.ack_at - time.monotonic() if wait_seq == str(server.seq) else 0
            if delay > 0:
                time.sleep(min(delay, 0.25))
        with server.state_lock:
            now = time.monotonic()
            pending = server.seq if now < server.ack_at else None
            if pending is None and server.seq:
                server.completed = server.seq
                if not submitting:
                    server.reports.setdefault(server.seq, now)
            if submitting:
                assert pending is None
                assert self.headers["X-CS80-Session"] == "simulated"
                assert self.headers["X-CS80-Lease"] == "fixture"
                if self.path == "/api/frame":
                    assert len(body) == 800 * 1280 * 3
                else:
                    assert self.headers["X-CS80-Base"] == str(server.completed)
                    tiles = int.from_bytes(body[:4], "little")
                    assert len(body) == 4 + tiles * 1028
                server.seq += 1
                pending = server.seq
                server.ack_at = now + server.post_delay + server.ack_delay
                server.ack_times[server.seq] = (now, server.ack_at)
            value = {"session": "simulated", "ready": True, "accepted": server.seq,
                     "pending": pending, "completed": server.completed,
                     "need_full": server.completed is None, "lease": "fixture",
                     "queued": submitting, "ack_wait": True}
        if submitting:
            time.sleep(server.post_delay)
        self.reply(value)


def run(binary, animated, preview, seconds, post_delay, ack_delay):
    widget = "runcat" if animated else "note"
    layout = {"version": 2, "activePage": "fixture", "layoutRevision": "1", "pages": [
        {"id": "fixture", "type": "grid", "widgets": [
            {"id": "content", "type": widget, "cell": [0, 0, 5, 4],
             "config": {"text": "CS80 fixed workload"}},
        ]},
    ]}
    with LoopbackServer(("127.0.0.1", 0)) as server, tempfile.TemporaryFile() as log:
        server.layout = layout
        server.state_lock = threading.Lock()
        server.seq, server.completed, server.ack_at = 0, None, 0
        server.ack_times, server.reports = {}, {}
        server.post_delay, server.ack_delay = post_delay, ack_delay
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1] if preview else 0
        started = time.monotonic()
        process = subprocess.Popen(
            [binary, "--host", f"http://127.0.0.1:{server.server_port}", "--push",
             "--fps", "10", "--preview-bind", "127.0.0.1", "--preview-port", str(port),
             "--notify-sound", "off"],
            stdout=log, env={**os.environ, "CS80_RENDER_PERF": "1"},
        )
        preview_ms = None
        previous_png = None
        preview_at = None
        intervals = []
        try:
            while time.monotonic() - started < seconds:
                if preview:
                    try:
                        with urlopen(f"http://127.0.0.1:{port}/preview.png", timeout=1) as response:
                            if response.status == 200:
                                png = response.read()
                                assert png.startswith(b"\x89PNG\r\n\x1a\n")
                                now = time.monotonic()
                                if preview_ms is None:
                                    preview_ms = (now - started) * 1000
                                if png != previous_png:
                                    if preview_at is not None:
                                        intervals.append((now - preview_at) * 1000)
                                    previous_png, preview_at = png, now
                    except URLError:
                        pass
                time.sleep(0.05)
        finally:
            cutoff = time.monotonic()
            process.terminate()
            _, status, usage = os.wait4(process.pid, 0)
            process.returncode = os.waitstatus_to_exitcode(status)
            wall = time.monotonic() - started
            server.shutdown()
            thread.join()
        assert process.returncode in (0, -15), process.returncode
        assert not server.fixture_errors, server.fixture_errors
        assert not preview or preview_ms is not None
        log.seek(0)
        samples = defaultdict(list)
        for line in log.read().decode().splitlines():
            if line.startswith("perf "):
                _, stage, value = line.split()
                samples[stage].append(int(value))
        assert samples["render"] and samples["http_submit"] and samples["ack_observed"]
        with server.state_lock:
            for seq, (accepted, ack_at) in server.ack_times.items():
                if ack_at > cutoff:
                    continue
                samples["simulated_ack"].append(round((ack_at - accepted) * 1_000_000))
                reported = server.reports.get(seq)
                if reported is not None and reported <= cutoff:
                    samples["simulated_ack_report_delay"].append(round((reported - ack_at) * 1_000_000))
    rss_mib = usage.ru_maxrss / (1024**2 if sys.platform == "darwin" else 1024)
    return {
        "case": f"{'animation' if animated else 'static'}/preview={preview}",
        "load": os.getloadavg()[0], "wall_s": round(wall, 2),
        "measurement_s": round(cutoff - started, 3),
        "simulated_acks_per_second": round(len(samples["simulated_ack"]) / (cutoff - started), 3),
        "client_acks_observed_per_second": round(len(samples["ack_observed"]) / wall, 3),
        "cpu_percent": round(100 * (usage.ru_utime + usage.ru_stime) / wall, 2),
        "peak_rss_mib": round(rss_mib, 2),
        "first_png_ms": round(preview_ms, 2) if preview_ms is not None else None,
        "max_png_change_interval_ms": round(max(intervals), 2) if intervals else None,
        "pixel_wire_allocations": len(samples["buffer_bytes"]),
        "pixel_wire_requested_bytes": sum(samples.pop("buffer_bytes")),
        "stages_us": {
            stage: {"n": len(values), **{
                f"p{p}": sorted(values)[math.ceil(len(values) * p / 100) - 1]
                for p in (50, 95, 99)
            }}
            for stage, values in samples.items() if values and stage not in CACHE_COUNTERS
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("--seconds", type=float, default=12)
    parser.add_argument("--post-ms", type=float, default=5)
    parser.add_argument("--ack-ms", type=float, default=35)
    args = parser.parse_args()
    print(json.dumps({"simulated_post_ms": args.post_ms, "simulated_ack_ms": args.ack_ms}), flush=True)
    for animated in (False, True):
        for preview in (False, True):
            print(json.dumps(run(args.binary, animated, preview, args.seconds,
                                 args.post_ms / 1000, args.ack_ms / 1000)), flush=True)
