"""无设备夜间调光回归：python3 panel/test_night.py"""
import http.client
import io
import json
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

import host


def at(hh, mm=0):
    return hh * 60 + mm


def check_window():
    # 00:00–07:00（不跨零点）
    assert host._in_window(at(0), at(0), at(7)) is True
    assert host._in_window(at(3), at(0), at(7)) is True
    assert host._in_window(at(6, 59), at(0), at(7)) is True
    assert host._in_window(at(7), at(0), at(7)) is False      # 右开：7:00 恢复白天
    assert host._in_window(at(12), at(0), at(7)) is False
    assert host._in_window(at(23, 59), at(0), at(7)) is False
    # 23:00–07:00（跨零点）
    assert host._in_window(at(23), at(23), at(7)) is True
    assert host._in_window(at(2), at(23), at(7)) is True
    assert host._in_window(at(12), at(23), at(7)) is False
    assert host._in_window(at(22, 59), at(23), at(7)) is False
    # 非法/空窗口
    assert host._in_window(at(1), None, at(7)) is False
    assert host._in_window(at(1), at(7), at(7)) is False
    # 时间解析
    assert host._hm_minutes("07:30") == 450
    assert host._hm_minutes("7:30") == 450
    assert host._hm_minutes("bad") is None
    # 默认值：00:00–07:00 / 亮度 5，enabled 默认开
    real = host.load_config
    host.load_config = lambda: {}
    try:
        assert host._night_cfg() == {"from": "00:00", "to": "07:00", "brightness": 5}
        host.load_config = lambda: {"night": {"enabled": False, "from": "23:00"}}
        cfg = host._night_cfg()
        assert cfg["enabled"] is False and cfg["from"] == "23:00" and cfg["brightness"] == 5
    finally:
        host.load_config = real


class NightBrightnessTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        clock = Mock()
        for setting in (patch("host.CONF_DIR", directory.name), patch("host.BRIGHTNESS_PIN", 0),
                        patch.object(host.time, "localtime", clock)):
            setting.start()
            self.addCleanup(setting.stop)
        self.clock = clock
        self.set_time(20, 12)
        self.config = {"brightness": 60, "night": {"from": "23:00", "to": "07:00", "brightness": 5}}
        host.save_config(self.config)
        with patch("host.threading.Thread"):
            self.device = host.Device()
        self.connect(60)

    def set_time(self, day, hour):
        self.clock.return_value = time.struct_time((2026, 12, day, hour, 0, 0, 0, 0, -1))

    def connect(self, current):
        self.proc = Mock(stdin=io.BytesIO())
        self.proc.poll.return_value = None
        with self.device._q_lock:
            self.device.proc = self.proc
            self.device.session += 1
            self.device.status = {"device": "connecting"}
        self.device._sidecar_event(self.proc, {"event": "ready"})
        self.reply(b"\x03\x04\x00", event="state", brightness=current)

    def reply(self, payload, **event):
        self.device._write_next()
        self.assertEqual(self.proc.stdin.getvalue(), payload)
        self.proc.stdin.seek(0)
        self.proc.stdin.truncate()
        self.device._sidecar_event(self.proc, {"ok": 1, **event})

    def read(self, value):
        self.assertTrue(self.device.control(4))
        self.reply(b"\x03\x04\x00", event="state", brightness=value)

    def write(self, value):
        self.reply(bytes([3, 1, value]), event="brightness", value=value)

    def enter_night(self):
        self.set_time(20, 23)
        self.assertTrue(host._night_tick(self.device))
        self.write(5)
        self.read(5)

    def test_window(self):
        check_window()

    def test_button_override_survives_midnight_and_reconnect_then_restores_day(self):
        self.enter_night()
        self.read(5)
        self.set_time(21, 0)
        self.read(25)
        self.assertEqual(self.device.status["night"], {"active": True, "value": 5, "override": 25})
        self.assertTrue(host._night_tick(self.device))
        self.read(25)
        self.device._device_down(self.proc)
        self.connect(100)
        self.write(25)
        self.read(25)
        self.assertEqual(host.load_config(), self.config)
        self.set_time(21, 7)
        self.assertFalse(host._night_tick(self.device))
        self.write(60)
        self.read(60)
        self.assertEqual(self.device.status["night"], {"active": False})
        self.assertEqual(host.load_config(), self.config)
        self.read(65)
        self.assertEqual(host.load_config()["brightness"], 65)

    def test_slider_ignores_older_state_and_disable_restores_day_after_disconnect(self):
        self.enter_night()
        for _ in range(2):
            self.assertTrue(self.device.control(4))

        def move_slider(server):
            client = http.client.HTTPConnection(*server.server_address, timeout=4)
            try:
                client.request("POST", "/api/control", json.dumps({"cmd": "brightness", "value": 25}))
                response = client.getresponse()
                return response.status, json.load(response)
            finally:
                client.close()

        handler = type("NightHandler", (host.Handler,), {"device": self.device})
        with host.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server, ThreadPoolExecutor() as pool:
            serving = pool.submit(server.serve_forever)
            try:
                request = pool.submit(move_slider, server)
                with self.device._q_lock:
                    self.assertTrue(self.device._q_lock.wait_for(lambda: len(self.device._queue) == 3, 2))
                for _ in range(2):
                    self.reply(b"\x03\x04\x00", event="state", brightness=5)
                self.assertFalse(request.done())
                self.assertEqual(self.device.night_override, 25)
                self.assertEqual(host.load_config(), self.config)
                self.write(25)
                status, payload = request.result(1)
                self.assertEqual(status, 200)
                self.assertTrue(payload["ok"])
            finally:
                server.shutdown()
                serving.result(1)
        self.read(25)
        self.device._device_down(self.proc)
        self.config["night"]["enabled"] = False
        host.save_config(self.config)
        self.assertFalse(host._night_tick(self.device))
        self.connect(100)
        self.write(60)
        self.read(60)
        self.assertEqual(host.load_config(), self.config)

    def test_next_night_resets_override_without_daytime_tick(self):
        self.enter_night()
        self.read(25)
        self.set_time(21, 23)
        self.assertTrue(host._night_tick(self.device))
        self.write(5)
        self.assertIsNone(self.device.status["night"]["override"])
        self.assertEqual(host.load_config(), self.config)

    def test_day_restore_retries_after_queue_full_without_learning_night_value(self):
        self.enter_night()
        self.read(25)
        for _ in range(4):
            self.assertTrue(self.device.control(4))
        self.set_time(21, 7)
        self.assertFalse(host._night_tick(self.device))
        self.assertEqual(self.device.request_control(1, 80), {"ok": False, "err": "queue"})
        for _ in range(4):
            self.reply(b"\x03\x04\x00", event="state", brightness=25)
        self.write(60)
        self.read(60)
        self.assertEqual(host.load_config(), self.config)


if __name__ == "__main__":
    unittest.main()
