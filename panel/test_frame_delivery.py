"""No-device regression tests for the host-to-sidecar frame protocol."""
import http.client
import io
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from host import Device, Handler, Saver, ThreadingHTTPServer

WIDTH, HEIGHT = 800, 1280


class Sidecar:
    def __init__(self, device):
        self.device = device
        self.stdin = io.BytesIO()
        self.pixels = bytes(WIDTH * HEIGHT * 2)

    def poll(self):
        return None

    def consume(self, ok=True):
        """Consume exactly one queued frame and report the simulated device ACK."""
        self.device._write_next()
        return self.ack(ok)

    def ack(self, ok=True):
        command = self.take()
        kind = {1: "frame", 2: "patch", 4: "saver"}[command[0]]
        if kind == "frame" and ok:
            pixels = bytearray()
            for r, g, b in zip(command[1::3], command[2::3], command[3::3]):
                pixels.extend((((b & 248) << 8) | ((g & 252) << 3) | (r >> 3)).to_bytes(2, "little"))
            self.pixels = bytes(pixels)
        self.device._sidecar_event(self, {"event": kind, "ok": int(ok)})
        return kind

    def take(self):
        command = self.stdin.getvalue()
        self.stdin.seek(0)
        self.stdin.truncate()
        return command


class FrameTests(unittest.TestCase):
    def setUp(self):
        for setting in (patch("host.load_config", return_value={}), patch("host.save_config"),
                        patch("host._night_window", return_value=(None, None)), patch("host.BRIGHTNESS_PIN", 0)):
            setting.start()
            self.addCleanup(setting.stop)
        self.device = Device(no_device=True)
        self.sidecar = Sidecar(self.device)
        self.device.proc = self.sidecar
        self.device.status["device"] = "up"

    def submit(self, body, base=None):
        state = self.device.claim_source("browser", "browser-test")
        return self.device.submit_frame(body, state["session"], base, lease=state["lease"])

    def test_reject_invalidates_base_until_latest_full_frame_is_confirmed(self):
        red = b"\xff\x00\x00"
        green = b"\x00\xff\x00"
        blue = b"\x00\x00\xff"
        pixels = WIDTH * HEIGHT
        accepted = self.submit(b"\x01" + red * pixels)
        self.assertTrue(accepted["queued"])
        self.assertIsNone(accepted["completed"])
        self.sidecar.consume()
        base = str(accepted["accepted"])
        tile = b"\x02\x01\x00\x00\x00\x00\x00\x00\x00" + b"\xe0\x07" * 512
        queued = self.submit(tile, base)
        self.assertEqual(self.submit(tile, base)["reason"], "busy")
        self.sidecar.consume(ok=False)
        failed = self.device.frame_status()
        self.assertEqual(failed["failed"], queued["accepted"])
        self.assertEqual(failed["completed"], int(base))
        self.assertEqual(self.submit(tile, base)["reason"], "need-full")
        latest = self.submit(b"\x01" + green + blue + red * (pixels - 2))
        self.sidecar.consume()
        self.assertEqual(self.device.frame_status()["completed"], latest["accepted"])
        self.assertEqual(self.sidecar.pixels, b"\xe0\x07\x00\xf8" + b"\x1f\x00" * (pixels - 2))

    def test_disconnect_marks_in_flight_frame_failed(self):
        queued = self.submit(b"\x01" + b"\x00" * (WIDTH * HEIGHT * 3))
        self.device._write_next()
        self.assertTrue(self.sidecar.take())
        self.device._device_down(self.sidecar)
        state = self.device.frame_status()
        self.assertFalse(state["ready"])
        self.assertIsNone(state["pending"])
        self.assertEqual(state["failed"], queued["accepted"])
        self.assertTrue(state["need_full"])
        self.device._write_next()
        self.assertEqual(self.sidecar.stdin.getvalue(), b"")

    def wait_queued(self, count):
        with self.device._q_lock:
            self.assertTrue(self.device._q_lock.wait_for(lambda: len(self.device._queue) == count, 2))

    def test_concurrent_full_replacement_preserves_control_fifo_and_acks(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            bright = pool.submit(self.device.request_control, 1, 25, 3)
            self.wait_queued(1)
            first = self.submit(b"\x01first")
            audio = pool.submit(self.device.audio, 5, timeout=3)
            self.wait_queued(3)
            start = threading.Barrier(2)

            def enqueue_power():
                start.wait(2)
                return self.device.request_control(2, timeout=3)

            power = pool.submit(enqueue_power)
            start.wait(2)
            second = self.submit(b"\x01second")
            self.wait_queued(4)
            latest = self.submit(b"\x01latest")
            self.assertEqual(second["failed"], first["accepted"])
            self.assertEqual(latest["failed"], second["accepted"])
            self.assertEqual(latest["pending"], latest["accepted"])
            self.assertIsNone(latest["completed"])

            for payload, event, future in (
                (b"\x03\x01\x19", {"event": "brightness", "ok": 1}, bright),
                (b"\x05\x05" + bytes(15), {"event": "audio", "ok": 1, "sub": 5, "n": 1}, audio),
                (b"\x03\x02\x00", {"event": "power", "ok": 0}, power),
            ):
                self.device._write_next()
                self.assertEqual(self.sidecar.take(), payload)
                self.assertFalse(future.done())
                self.device._sidecar_event(self.sidecar, event)
                self.assertEqual(future.result(1), event)

            self.device._write_next()
            self.assertEqual(self.sidecar.take(), b"\x01latest")
            self.assertEqual(self.submit(b"\x01busy")["reason"], "busy")
            self.assertIsNone(self.device.frame_status()["completed"])
            self.device._sidecar_event(self.sidecar, {"event": "frame", "ok": 1})
            self.assertEqual(self.device.frame_status()["completed"], latest["accepted"])
            self.assertEqual(self.device._q_bytes, 0)

    def test_full_queue_and_byte_limit_preserve_admitted_commands(self):
        for cmd in (2, 3, 5):
            self.assertTrue(self.device.control(cmd))
        first = self.submit(b"\x01first")
        self.assertTrue(first["queued"])
        self.assertEqual(self.device.request_control(4), {"ok": False, "err": "queue"})
        self.assertEqual(self.device.audio_block(0, b"mp3"), {"ok": False, "err": "queue"})
        self.device.Q_MAX_BYTES = self.device._q_bytes
        too_large = self.submit(b"\x01larger")
        self.assertEqual(too_large["reason"], "queue")
        self.assertEqual(too_large["pending"], first["accepted"])
        self.assertIsNone(too_large["failed"])
        latest = self.submit(b"\x01newer")
        self.assertTrue(latest["queued"])
        self.assertEqual(latest["failed"], first["accepted"])
        for cmd, name in ((2, "power"), (3, "power"), (5, "hello")):
            self.device._write_next()
            self.assertEqual(self.sidecar.take(), bytes([3, cmd, 0]))
            self.device._sidecar_event(self.sidecar, {"event": name, "ok": 1})
        self.device._write_next()
        self.assertEqual(self.sidecar.take(), b"\x01newer")

    def test_full_replaces_queued_patch_but_only_full_ack_advances_base(self):
        base = self.submit(b"\x01base")
        self.sidecar.consume()
        patch = self.submit(b"\x02patch", str(base["accepted"]))
        full = self.submit(b"\x01full")
        self.assertEqual(full["failed"], patch["accepted"])
        self.assertEqual(full["completed"], base["accepted"])
        self.device._write_next()
        self.assertEqual(self.sidecar.take(), b"\x01full")
        self.device._sidecar_event(self.sidecar, {"event": "patch", "ok": 1})
        self.assertEqual(self.device.frame_status()["completed"], base["accepted"])
        self.device._sidecar_event(self.sidecar, {"event": "frame", "ok": 1})
        self.assertEqual(self.device.frame_status()["completed"], full["accepted"])

    def test_disconnect_reports_inflight_and_queued_commands_without_replay(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            audio = pool.submit(self.device.audio_block, 0, b"mp3")
            self.wait_queued(1)
            self.device._write_next()
            self.assertEqual(self.sidecar.take()[:1], b"\x06")
            power = pool.submit(self.device.request_control, 3, timeout=3)
            self.wait_queued(1)
            frame = self.submit(b"\x01frame")
            self.device._sidecar_event(self.sidecar, {"event": "lost", "reason": "test"})
            for future in (audio, power):
                self.assertEqual(future.result(1), {"ok": False, "err": "device-down"})
            self.assertEqual(self.device.frame_status()["failed"], frame["accepted"])
            self.assertEqual(self.device._q_bytes, 0)
            self.assertEqual(self.device.request_control(2), {"ok": False, "err": "device-down"})
            new_sidecar = Sidecar(self.device)
            with self.device._q_lock:
                self.device.proc = new_sidecar
                self.device.session += 1
                self.device.status["device"] = "up"
            new_power = pool.submit(self.device.request_control, 2, timeout=3)
            self.wait_queued(1)
            self.device._write_next()
            self.assertEqual(new_sidecar.take(), b"\x03\x02\x00")
            self.assertFalse(self.device._sidecar_event(self.sidecar, {"event": "power", "ok": 1}))
            self.assertFalse(new_power.done())
            self.device._sidecar_event(new_sidecar, {"event": "power", "ok": 1})
            self.assertTrue(new_power.result(1)["ok"])


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        with patch("host.load_config", return_value={}):
            self.device = Device(no_device=True)
        self.sidecar = Sidecar(self.device)
        self.device.proc = self.sidecar
        self.device.status["device"] = "up"
        self.frame = b"\x01" + bytes(WIDTH * HEIGHT * 3)
        self.patch = b"\x02" + b"\x01\x00\x00\x00" + bytes(1028)

    def with_claim(self, claim, body=None, base=None):
        return self.device.submit_frame(self.frame if body is None else body, claim["session"],
                                        base, lease=claim["lease"])

    def test_http_claim_and_frame_ack_are_separate(self):
        handler = type("TestHandler", (Handler,), {"device": self.device})
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            client = http.client.HTTPConnection(*server.server_address, timeout=3)

            def request(method, path, body=None, headers=None):
                client.request(method, path, body, headers or {})
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                return json.load(response)

            try:
                browser = request("POST", "/api/push/claim", headers={
                    "X-CS80-Source": "browser", "X-CS80-Client": "tab",
                })
                headers = {"X-CS80-Session": browser["session"], "X-CS80-Lease": browser["lease"]}
                frame = self.frame[1:]
                self.assertEqual(request("POST", "/api/frame", frame)["reason"], "source")
                enqueued = request("POST", "/api/frame", frame, headers)
                self.assertTrue(enqueued["queued"])
                self.assertIsNone(enqueued["completed"])
                self.sidecar.consume()
                confirmed = request("GET", "/api/push/status")
                self.assertEqual(confirmed["completed"], enqueued["accepted"])
                self.assertNotIn("lease", confirmed)
            finally:
                client.close()
                server.shutdown()
                thread.join()

    def test_http_rust_claim_waits_for_ack_or_saver_handoff(self):
        handler = type("TestHandler", (Handler,), {"device": self.device})
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server, ThreadPoolExecutor() as pool:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()

            def wait_claim(seq):
                client = http.client.HTTPConnection(*server.server_address, timeout=2)
                try:
                    client.request("POST", "/api/push/claim", headers={
                        "X-CS80-Source": "rust", "X-CS80-Client": "rust",
                        "X-CS80-Wait-Ack": str(seq),
                    })
                    response = client.getresponse()
                    self.assertEqual(response.status, 200)
                    return json.load(response)
                finally:
                    client.close()

            try:
                for event in ("ack", "saver"):
                    with self.subTest(event=event):
                        rust = self.device.claim_source("rust", "rust")
                        seq = self.with_claim(rust)["accepted"]
                        self.device._write_next()
                        waiting = threading.Event()
                        cond_wait = self.device._q_lock.wait

                        def signal_wait(timeout):
                            waiting.set()
                            return cond_wait(timeout)

                        with patch.object(self.device._q_lock, "wait", side_effect=signal_wait):
                            response = pool.submit(wait_claim, seq)
                            self.assertTrue(waiting.wait(2))
                            self.assertFalse(response.done())
                            if event == "ack":
                                self.device._sidecar_event(self.sidecar, {"event": "frame", "ok": 1})
                                result = response.result(2)
                                self.assertEqual(result["completed"], seq)
                                self.assertEqual(result["lease"], rust["lease"])
                                self.assertIsNone(result["pending"])
                            else:
                                self.device.start_saver()
                                result = response.result(2)
                                self.assertIsNone(result["lease"])
                                self.assertEqual(result["pending"], seq)
            finally:
                server.shutdown()
                thread.join()

    def test_rust_preempts_browser_and_drains_an_in_flight_frame(self):
        browser = self.device.claim_source("browser", "browser")
        old = self.with_claim(browser)
        self.device._write_next()
        rust = self.device.claim_source("rust", "rust")
        self.assertNotEqual(rust["lease"], browser["lease"])
        self.assertEqual(self.with_claim(browser)["reason"], "source")
        self.assertEqual(self.with_claim(rust)["reason"], "busy")
        self.sidecar.ack()
        self.assertEqual(self.with_claim(rust, self.patch, str(old["accepted"]))["reason"], "need-full")
        self.assertTrue(self.with_claim(rust)["queued"])

    def test_manual_and_automatic_saver_exit_fence_both_old_sources(self):
        for by_lock in (False, True):
            with self.subTest(by_lock=by_lock):
                rust = self.device.claim_source("rust", "rust")
                saver = Saver(self.device)
                proc = Mock()
                proc.poll.return_value = None
                cfg = {"file": "test", "autoLock": True}
                with patch.object(saver, "_path", return_value="/fake/test"), \
                     patch("host.shutil.which", return_value="/fake/ffmpeg"), \
                     patch("host.subprocess.Popen", return_value=proc), \
                     patch("host.threading.Thread"):
                    if by_lock:
                        saver.sync_lock_state(True, cfg)
                    else:
                        self.assertTrue(saver.start(cfg["file"]))
                token = saver.token
                self.assertTrue(token)
                self.assertEqual(self.with_claim(rust)["reason"], "source")
                self.assertIsNone(self.device.claim_source("browser", "browser")["lease"])
                self.assertTrue(self.device.submit_frame(b"\x04" + bytes(WIDTH * HEIGHT * 2),
                                                          saver_token=token)["queued"])
                if by_lock:
                    saver.sync_lock_state(False, cfg)
                else:
                    saver.stop()
                self.assertEqual(self.with_claim(rust)["reason"], "source")
                late_saver = self.device.submit_frame(b"\x04" + bytes(WIDTH * HEIGHT * 2),
                                                     saver_token=token)
                self.assertEqual(late_saver["reason"], "source")
                self.device._write_next()
                self.assertEqual(self.sidecar.stdin.getvalue(), b"")
                resumed = self.device.claim_source("rust", "rust")
                self.assertTrue(self.with_claim(resumed)["queued"])
                self.assertEqual(self.sidecar.consume(), "frame")

    def test_preview_only_rust_restart_and_browser_fallback(self):
        self.assertIsNone(Device(no_device=True).claim_source("browser", "edit-only")["lease"])
        with patch("host.time.monotonic", return_value=0):
            # Preview and edit-only clients can read status without acquiring a lease.
            for _ in range(2):
                self.assertIsNone(self.device.frame_status()["source"])
            browser = self.device.claim_source("browser", "browser")
            self.assertTrue(browser["lease"])
            self.assertIsNone(self.device.claim_source("browser", "other-tab")["lease"])
            rust = self.device.claim_source("rust", "rust-original")
            self.assertIsNone(self.device.claim_source("rust", "rust-restarted")["lease"])
            self.assertTrue(self.with_claim(rust)["queued"])
        with patch("host.time.monotonic", return_value=6):
            restarted = self.device.claim_source("rust", "rust-restarted")
            self.assertTrue(restarted["lease"])
            self.assertNotEqual(restarted["lease"], rust["lease"])
            self.assertEqual(self.with_claim(rust)["reason"], "source")
            self.assertEqual(self.with_claim(browser)["reason"], "source")
            # A frame queued by the old Rust process must never reach stdin.
            self.device._write_next()
            self.assertFalse(self.sidecar.stdin.getvalue())
            self.assertEqual(self.with_claim(restarted, self.patch)["reason"], "need-full")
            self.assertTrue(self.with_claim(restarted)["queued"])
            self.sidecar.consume()
        with patch("host.time.monotonic", return_value=12):
            fallback = self.device.claim_source("browser", "browser")
            self.assertTrue(fallback["lease"])
            self.assertNotEqual(fallback["lease"], browser["lease"])
            self.assertEqual(self.with_claim(restarted)["reason"], "source")
            self.assertEqual(self.with_claim(fallback, self.patch)["reason"], "need-full")
            self.assertTrue(self.with_claim(fallback)["queued"])
            self.assertEqual(self.sidecar.consume(), "frame")


if __name__ == "__main__":
    unittest.main()
