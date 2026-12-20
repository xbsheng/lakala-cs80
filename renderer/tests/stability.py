"""Replay the CS80 renderer workload against a loopback device simulator."""

import argparse
from array import array
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
import math
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from PIL import Image

from render_perf import CACHE_COUNTERS, Host, LoopbackServer


WIDTH, HEIGHT = 800, 1280
TILE_W, TILE_H = 32, 16
TILE_ROW = TILE_W * 2
TILE_BYTES = TILE_ROW * TILE_H
POST_DELAY, ACK_DELAY = 0.120, 0.180
CLAIM_WAIT = 0.250
OUTAGE = 3.0  # More than one layout/screensaver poll (2 s).
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def note(page_id, text):
    return {"id": page_id, "type": "grid", "widgets": [
        {"id": "note", "type": "note", "cell": [0, 0, 5, 4], "config": {"text": text}},
    ]}


PAGES = [
    {"id": "animation", "type": "grid", "widgets": [
        {"id": "cat", "type": "runcat", "cell": [0, 0, 5, 4], "config": {}},
    ]},
    note("reference", "Offscreen reference"),
    note("disconnect", "Recovered from disconnect"),
    note("saver", "Returned from screensaver"),
    note("final", "Final stable frame"),
]


def layout(active):
    return {"version": 2, "activePage": active, "layoutRevision": "stability-v1", "pages": PAGES}


def bgr565(rgb):
    pixels = array("H", ((b >> 3) << 11 | (g >> 2) << 5 | r >> 3
                         for r, g, b in struct.iter_unpack("BBB", rgb)))
    if sys.byteorder != "little":
        pixels.byteswap()
    return pixels.tobytes()


def apply_patch(frame, body):
    assert len(body) >= 4, "truncated patch header"
    count, = struct.unpack_from("<I", body)
    assert 0 < count <= 120 and len(body) == 4 + count * (4 + TILE_BYTES), "bad patch length"
    frame = bytearray(frame)
    seen = set()
    for offset in range(4, len(body), 4 + TILE_BYTES):
        x, y = struct.unpack_from("<HH", body, offset)
        assert x % TILE_W == y % TILE_H == 0 and x < WIDTH and y < HEIGHT, (x, y)
        assert (x, y) not in seen, (x, y)
        seen.add((x, y))
        for row in range(TILE_H):
            dst = ((y + row) * WIDTH + x) * 2
            src = offset + 4 + row * TILE_ROW
            frame[dst:dst + TILE_ROW] = body[src:src + TILE_ROW]
    return bytes(frame)


class Device:
    """One outstanding frame. Apply it at the simulated ACK, never at POST return."""

    def __init__(self, ack_wait):
        self.lock = threading.Condition()
        self.ack_wait = ack_wait
        self.blocking_claims = 0
        self.active = "animation"
        self.online = True
        self.saver = False
        self.session = 1
        self.lease = 1
        self.seq = 0
        self.completed = None
        self.pending = None
        self.frame = None
        self.need_full = True
        self.confirmations = []
        self.recoveries = []
        self.dropped = 0

    def advance(self, now):
        if self.pending is None or now < self.pending[1]:
            return
        seq, ack_at, lease, path, frame = self.pending
        self.pending = None
        self.completed = seq
        if self.lease == lease:
            changed = frame != self.frame
            self.frame = frame
            self.need_full = False
            self.confirmations.append((seq, ack_at, path, changed))

    def status(self, queued=False):
        return {"session": str(self.session), "ready": self.online, "accepted": self.seq,
                "pending": self.pending[0] if self.pending else None, "completed": self.completed,
                "need_full": self.need_full, "lease": str(self.lease) if self.online and not self.saver else None,
                "queued": queued, "ack_wait": self.ack_wait and self.online and not self.saver}

    def claim(self, wait_seq, now):
        if wait_seq is not None:
            assert self.ack_wait, "renderer requested ACK waiting from a polling-only host"
            pending = self.pending
            if pending and wait_seq == str(pending[0]) and self.online and not self.saver:
                self.blocking_claims += 1
                lease = self.lease
                self.lock.wait_for(lambda: self.pending is not pending or self.lease != lease,
                                   timeout=min(CLAIM_WAIT, pending[1] - now))
                self.advance(time.monotonic())
        return self.status()

    def submit(self, path, headers, body, now):
        assert self.online and not self.saver, "renderer posted during outage or screensaver"
        assert self.pending is None, "renderer posted before previous ACK"
        assert headers["X-CS80-Session"] == str(self.session), "stale session"
        assert headers["X-CS80-Lease"] == str(self.lease), "stale lease"
        if path == "/api/frame":
            assert len(body) == WIDTH * HEIGHT * 3, "incorrect RGB888 length"
            frame = bgr565(body)
        else:
            assert not self.need_full and headers["X-CS80-Base"] == str(self.completed), "wrong patch base"
            frame = apply_patch(self.frame, body)
        self.seq += 1
        self.pending = (self.seq, now + POST_DELAY + ACK_DELAY, self.lease, path, frame)
        return self.status(queued=True)

    def inject(self, fault):
        # Called with a frame in flight, during the POST delay, subject to the device lock.
        self.active = fault
        self.need_full = True
        self.frame = None
        self.lease += 1
        if fault == "disconnect":
            self.online = False
            self.session += 1
            self.pending = self.completed = None
            self.dropped += 1
        else:
            self.saver = True
        self.lock.notify_all()


class StabilityHost(Host):
    def do_GET(self):
        device = self.server.device
        with device.lock:
            if self.path == "/api/layout":
                value = layout(device.active)
            elif self.path == "/api/screensaver":
                value = {"saver": {"playing": device.saver}}
            elif self.path == "/api/data/system":
                value = {"cpu": 0.35, "mem": 4, "memTotal": 16, "host": "Fixture", "fetchedAt": 1}
            else:
                assert self.path.startswith("/api/data/"), self.path
                value = {"items": [], "fetchedAt": 1}
        self.reply(value)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        device = self.server.device
        with device.lock:
            now = time.monotonic()
            device.advance(now)
            if self.path == "/api/push/claim":
                assert self.headers["X-CS80-Source"] == "rust"
                value = device.claim(self.headers.get("X-CS80-Wait-Ack"), now)
            else:
                assert self.path in ("/api/frame", "/api/patch"), self.path
                assert "X-CS80-Wait-Ack" not in self.headers
                value = device.submit(self.path, self.headers, body, now)
        if value["queued"]:
            time.sleep(max(0, now + POST_DELAY - time.monotonic()))
        self.reply(value)


def read_preview(base, page=None):
    query = "" if page is None else "?" + urlencode({"page": page, "revision": "stability-v1"})
    with urlopen(base + "/preview.png" + query, timeout=3) as response:
        assert response.status in (200, 202), response.status
        if page is not None:
            assert response.headers["X-CS80-Preview-Page"] == page
            assert response.headers["X-CS80-Layout-Revision"] == "stability-v1"
        png = response.read()
        if response.status == 200:
            assert png.startswith(PNG_MAGIC)
        return response.headers["X-CS80-Preview-Page"], png if response.status == 200 else None


def preview_client(base, page, stop, expected):
    ok = 0
    while not stop.is_set():
        _, png = read_preview(base, page)
        if png:
            if expected is not None:
                assert png == expected, f"wrong PNG for {page}"
            ok += 1
        stop.wait(0.15)
    return ok


def golden(binary, host, directory, env):
    result = {}
    for page in ("reference", "disconnect", "saver", "final"):
        fixture = directory / "layout.json"
        fixture.write_text(json.dumps(layout(page)))
        output = directory / "golden.png"
        subprocess.run([binary, "--host", host, "--layout", str(fixture), "--once",
                        "--out", str(output), "--notify-sound", "off"],
                       check=True, timeout=20, stdout=subprocess.DEVNULL, env=env)
        png = output.read_bytes()
        with Image.open(BytesIO(png)) as image:
            assert image.size == (WIDTH, HEIGHT)
            result[page] = (png, bgr565(image.convert("RGB").tobytes()))
    assert len({frame for _, frame in result.values()}) == len(result), "ambiguous golden frames"
    return result


def proc_metrics(pid):
    rss = int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)]).strip())
    if sys.platform == "darwin":
        threads = len(subprocess.check_output(["ps", "-M", "-p", str(pid)]).splitlines()) - 1
    else:
        threads = int(subprocess.check_output(["ps", "-o", "nlwp=", "-p", str(pid)]).strip())
    assert rss > 0 and threads > 0
    return {"rss_mib": round(rss / 1024, 2), "threads": threads}


def emit(value):
    print(json.dumps(value), flush=True)


def percentiles(values):
    samples = sorted(values)
    return {f"p{p}": samples[math.ceil(len(samples) * p / 100) - 1] for p in (50, 95, 99)}


class Run:
    def __init__(self, server, process, log, preview, expected, sample_seconds):
        self.server, self.device = server, server.device
        self.process, self.log, self.preview, self.expected = process, log, preview, expected
        self.clients = []
        self.stages = defaultdict(list)
        self.resources = []
        self.started = time.monotonic()
        self.sample_seconds = sample_seconds
        self.next_sample = self.started + min(2, sample_seconds)
        self.animation_time = 0
        self.animation_frames = 0
        self.animation_renders = 0

    def read_perf(self):
        while True:
            position = self.log.tell()
            line = self.log.readline()
            if not line.endswith("\n"):
                self.log.seek(position)
                return
            if line.startswith("perf "):
                _, name, value = line.split()
                self.stages[name].append(int(value))

    def monitor(self):
        assert self.process.poll() is None, "renderer exited"
        assert not self.server.fixture_errors, self.server.fixture_errors
        for client in self.clients:
            if client.done():
                client.result()
        now = time.monotonic()
        if now >= self.next_sample:
            self.read_perf()
            latest = {key: self.stages[key][-1] for key in CACHE_COUNTERS if self.stages[key]}
            with self.device.lock:
                self.device.advance(now)
                confirmed = len(self.device.confirmations)
                active = self.device.active
            sample = {"elapsed_s": round(now - self.started, 2), "active_page": active,
                      "confirmed": confirmed,
                      **proc_metrics(self.process.pid), **latest}
            self.resources.append(sample)
            emit({"sample": sample})
            self.next_sample = now + self.sample_seconds

    def wait(self, predicate, reason, timeout=10):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.monitor()
            result = predicate()
            if result:
                return result
            time.sleep(0.025)
        raise AssertionError(f"timed out waiting for {reason}")

    def hold(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.monitor()
            time.sleep(max(0, min(0.05, deadline - time.monotonic())))

    def animate(self, seconds):
        device = self.device
        with device.lock:
            device.active = "animation"
            since = device.seq

        def has_patch():
            with device.lock:
                return any(seq > since and path == "/api/patch" for seq, _, path, _ in device.confirmations)

        self.wait(has_patch, "animation patch ACK")
        self.read_perf()
        renders = len(self.stages["frame"])
        started = time.monotonic()
        self.hold(seconds)
        ended = time.monotonic()
        self.read_perf()
        with device.lock:
            device.advance(ended)
            frames = sum(started < at <= ended and changed for _, at, _, changed in device.confirmations)
        self.animation_time += ended - started
        self.animation_frames += frames
        self.animation_renders += len(self.stages["frame"]) - renders

    def checkpoint(self, page, strict=False):
        device = self.device
        expected_png, expected_frame = self.expected[page]
        with device.lock:
            started = time.monotonic()
            previous_seq = device.seq
            device.active = page
            device.online = True
            device.saver = False

        def confirmed():
            with device.lock:
                device.advance(time.monotonic())
                if device.confirmations and device.confirmations[-1][0] > previous_seq:
                    seq, at, path, _ = device.confirmations[-1]
                    if strict or device.frame == expected_frame:
                        assert path == "/api/frame", "checkpoint requires a full frame"
                        assert device.frame == expected_frame, f"first recovered frame for {page} differs"
                        return seq, at
            return None

        seq, at = self.wait(confirmed, f"{page} full frame ACK")
        self.wait(lambda: read_preview(self.preview) == (page, expected_png), f"{page} active PNG")
        with device.lock:
            assert device.seq == seq and device.frame == expected_frame, "frame changed after checkpoint"
        recovery = {"checkpoint": page, "seq": seq, "confirmed_ms": round((at - started) * 1000, 1),
                    "bgr565_pixels_equal": WIDTH * HEIGHT, "active_png_equal": True}
        device.recoveries.append(recovery)
        emit(recovery)

    def fault(self, page):
        device = self.device

        def inject():
            with device.lock:
                remaining = device.pending[1] - time.monotonic() if device.pending else 0
                if remaining > ACK_DELAY:
                    device.inject(page)
                    return device.seq
            return None

        sequence = self.wait(inject, f"in-flight frame for {page}")
        self.hold(OUTAGE)
        # Preview stays live even when the simulated device denies pushes.
        self.wait(lambda: read_preview(self.preview) == (page, self.expected[page][0]),
                  f"{page} preview during fault")
        with device.lock:
            assert device.seq == sequence and not device.frame, "display received a frame during fault"
        self.checkpoint(page, strict=True)

    def summary(self, preview_reads):
        self.read_perf()
        caches = {key: max(self.stages[key]) for key in CACHE_COUNTERS}
        frame_counts = Counter(path for _, _, path, _ in self.device.confirmations)
        observed = self.stages["ack_observed"]
        ack = percentiles(observed)
        effective_fps = self.animation_frames / self.animation_time
        render_hz = self.animation_renders / self.animation_time
        assert min(preview_reads) > 0 and self.device.dropped == 1
        if self.device.ack_wait:
            assert self.device.blocking_claims > len(observed) / 2, "renderer mostly polled for ACKs"
        else:
            assert self.device.blocking_claims == 0, "polling-only host waited for an ACK"
        assert self.device.seq == self.device.completed and self.device.frame == self.expected["final"][1]
        assert frame_counts["/api/patch"] > frame_counts["/api/frame"] > 0
        assert 0 < caches["data_cache_entries"] <= 128 and 0 < caches["preview_cache_pages"] <= 8
        assert caches["preview_cache_bytes"] > 0 and len(self.resources) >= 2
        # Broad regression gates allow normal scheduler jitter on a shared test machine.
        assert 7 <= render_hz <= 12, render_hz
        assert 1 <= effective_fps <= 1 / (POST_DELAY + ACK_DELAY) + 0.2, effective_fps
        assert ack["p50"] >= 280_000 and ack["p95"] < 750_000, ack
        return {"result": "pass", "wall_s": round(time.monotonic() - self.started, 2),
                "animation_s": round(self.animation_time, 2), "render_hz": round(render_hz, 3),
                "effective_fps": round(effective_fps, 3), "changed_animation_frames": self.animation_frames,
                "confirmed_paths": dict(frame_counts), "dropped_in_flight": self.device.dropped,
                "blocking_claims": self.device.blocking_claims,
                "preview_200_by_client": preview_reads, "cache_peaks": caches,
                "rss_mib_peak_sampled": max(s["rss_mib"] for s in self.resources),
                "threads_peak_sampled": max(s["threads"] for s in self.resources),
                "latency_us": {stage: {"n": len(values), **percentiles(values)}
                               for stage, values in self.stages.items()
                               if values and stage not in caches and stage != "buffer_bytes"},
                "buffer_allocations": len(self.stages["buffer_bytes"]),
                "buffer_bytes_requested": sum(self.stages["buffer_bytes"])}


def run(binary, seconds, sample_seconds, ack_wait):
    emit({"mode": "simulated_loopback", "animation_target_hz": 10, "animation_target_s": seconds,
          "post_ms": POST_DELAY * 1000, "ack_ms_after_post": ACK_DELAY * 1000, "ack_wait": ack_wait})
    with LoopbackServer(("127.0.0.1", 0), StabilityHost) as server, tempfile.TemporaryDirectory() as tmp:
        server.device = Device(ack_wait)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        host = f"http://127.0.0.1:{server.server_port}"
        directory = Path(tmp)
        try:
            env = os.environ.copy()
            env.pop("CS80_NOTIFY_DEMO", None)
            expected = golden(binary, host, directory, env)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            preview = f"http://127.0.0.1:{port}"
            log_path = directory / "renderer.log"
            env["CS80_RENDER_PERF"] = "1"
            with log_path.open("w") as output, log_path.open() as log:
                process = subprocess.Popen([binary, "--host", host, "--push", "--fps", "10",
                                            "--preview-bind", "127.0.0.1", "--preview-port", str(port),
                                            "--notify-sound", "off"], stdout=output, stderr=output, env=env)
                trial = Run(server, process, log, preview, expected, sample_seconds)
                stop = threading.Event()
                try:
                    def preview_live():
                        try:
                            return read_preview(preview)[1]
                        except URLError as error:
                            if isinstance(error.reason, ConnectionRefusedError):
                                return None
                            raise

                    trial.wait(preview_live, "preview startup")
                    with ThreadPoolExecutor(max_workers=3) as clients:
                        trial.clients = [clients.submit(preview_client, preview, page, stop,
                                                       expected[page][0] if page else None)
                                         for page in (None, "reference", "final")]
                        try:
                            trial.animate(seconds / 3)
                            trial.fault("disconnect")
                            trial.animate(seconds / 3)
                            trial.fault("saver")
                            trial.animate(seconds / 3)
                            trial.checkpoint("final")
                            trial.hold(1)
                        finally:
                            stop.set()
                    emit(trial.summary([client.result() for client in trial.clients]))
                except Exception:
                    with log_path.open("rb") as diagnostic:
                        diagnostic.seek(max(0, log_path.stat().st_size - 8000))
                        print(diagnostic.read().decode(errors="replace"), file=sys.stderr)
                    raise
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
        finally:
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=lambda path: str(Path(path).resolve()))
    parser.add_argument("--seconds", type=float, default=1800, help="total seconds of measured animation")
    parser.add_argument("--sample-seconds", type=float, default=60)
    parser.add_argument("--legacy-poll", action="store_true", help="simulate a host without ACK waiting")
    args = parser.parse_args()
    if not (math.isfinite(args.seconds) and args.seconds >= 9 and
            math.isfinite(args.sample_seconds) and 1 <= args.sample_seconds <= args.seconds / 2):
        parser.error("require at least 9 seconds of animation and a sample period from 1 to half the run")
    run(args.binary, args.seconds, args.sample_seconds, ack_wait=not args.legacy_poll)
