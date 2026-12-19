"""No-device regression tests for the host-to-sidecar frame protocol."""
import http.client
import io
import json
import threading
import unittest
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
        self.device._write_next(self.device.q.get_nowait())
        return self.ack(ok)

    def ack(self, ok=True):
        command = self.stdin.getvalue()
        self.stdin.seek(0)
        self.stdin.truncate()
        kind = {1: "frame", 2: "patch", 4: "saver"}[command[0]]
        if kind == "frame" and ok:
            pixels = bytearray()
            for r, g, b in zip(command[1::3], command[2::3], command[3::3]):
                pixels.extend((((b & 248) << 8) | ((g & 252) << 3) | (r >> 3)).to_bytes(2, "little"))
            self.pixels = bytes(pixels)
        self.device._frame_result(self, {"event": kind, "ok": int(ok)})
        return kind


class FrameTests(unittest.TestCase):
    def setUp(self):
        with patch("host.load_config", return_value={}):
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
        self.device._device_down(self.sidecar)
        state = self.device.frame_status()
        self.assertFalse(state["ready"])
        self.assertIsNone(state["pending"])
        self.assertEqual(state["failed"], queued["accepted"])
        self.assertTrue(state["need_full"])
        self.device._write_next(self.device.q.get_nowait())
        self.assertEqual(self.sidecar.stdin.getvalue(), b"")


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

    def test_rust_preempts_browser_and_drains_an_in_flight_frame(self):
        browser = self.device.claim_source("browser", "browser")
        old = self.with_claim(browser)
        self.device._write_next(self.device.q.get_nowait())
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
                self.device._write_next(self.device.q.get_nowait())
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
            self.device._write_next(self.device.q.get_nowait())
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
