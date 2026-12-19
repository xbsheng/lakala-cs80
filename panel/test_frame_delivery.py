"""No-device regression tests for the host-to-sidecar frame protocol."""
import io
import unittest
from unittest.mock import patch

from host import Device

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
        return self.device.submit_frame(body, self.device.frame_status()["session"], base)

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


if __name__ == "__main__":
    unittest.main()
