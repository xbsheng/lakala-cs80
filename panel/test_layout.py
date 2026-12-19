"""无设备布局回归：python3 -m unittest discover -s panel -p test_layout.py"""

import copy
import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import host


LEGACY = {
    "version": 1,
    "theme": {"bg": "#112233"},
    "widgets": [{"id": "note", "type": "note", "cell": [0, 0, 2, 1],
                 "config": {"text": "保留这条备注"}}],
}
RUST = {"id": "stockpage", "name": "Rust 股票", "type": "rust", "page": "stock",
        "config": {"symbols": "sh600519", "extra": {"enabled": True}}}
CUSTOM = {"id": "legacy", "name": "旧版股票", "type": "custom", "module": "pages/stock.js",
          "config": {"symbols": "sz399001", "title": "旧版配置"}}


class LayoutTest(unittest.TestCase):
    def test_legacy_migration_is_idempotent(self):
        layout = host.migrate_layout(LEGACY)
        self.assertEqual(layout["version"], 2)
        self.assertEqual(layout["theme"], LEGACY["theme"])
        self.assertEqual(layout["activePage"], "main")
        self.assertEqual(layout["pages"][0]["widgets"], LEGACY["widgets"])
        self.assertEqual(layout["pages"][1], host.DEFAULT_LAYOUT["pages"][1])
        self.assertEqual(host.migrate_layout(layout), layout)

    def test_v2_does_not_gain_another_page(self):
        for page in (RUST, {"id": "stockpage", "type": "grid", "widgets": []}):
            with self.subTest(page=page):
                original = {"version": 2, "activePage": "stockpage", "pages": [page]}
                layout = host.migrate_layout(original)
                self.assertEqual(len(layout["pages"]), 1)
                self.assertEqual(layout["pages"][0]["type"], page["type"])
                self.assertEqual(host.migrate_layout(layout), layout)
                if page["type"] == "rust":
                    self.assertEqual(layout, original)

    def test_duplicate_repair_preserves_both_pages_and_active_selection(self):
        original = {"version": 2, "activePage": "stockpage", "pages": [
            RUST, {**CUSTOM, "id": "stockpage"}, {"id": "stockpage-2"}, {"name": "未命名"}
        ]}
        before = copy.deepcopy(original)
        layout = host.migrate_layout(original)
        self.assertEqual(original, before)
        self.assertEqual([page["id"] for page in layout["pages"]],
                         ["stockpage", "stockpage-3", "stockpage-2", "page3"])
        self.assertEqual(layout["activePage"], "stockpage")
        self.assertEqual(layout["pages"][0], RUST)
        self.assertEqual(layout["pages"][1], {**CUSTOM, "id": "stockpage-3"})
        self.assertEqual(host.migrate_layout(layout), layout)

    def test_layout_http_round_trip(self):
        unknown = {"type": "rust", "id": "future", "name": "未来模块", "page": "future",
                   "config": {"untouched": [1, 2]}, "extension": "keep"}
        cases = [
            LEGACY,
            {"version": 2, "activePage": "stockpage", "pages": [RUST]},
            {"version": 2, "activePage": "future", "theme": LEGACY["theme"],
             "pages": [host.migrate_layout(LEGACY)["pages"][0], RUST, CUSTOM, unknown]},
        ]
        with tempfile.TemporaryDirectory(dir=Path(host.HERE).parent) as tmp, \
                patch.object(host, "LAYOUT", str(Path(tmp) / "layout.json")), \
                ThreadingHTTPServer(("127.0.0.1", 0), host.Handler) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            url = f"http://127.0.0.1:{server.server_port}/api/layout"
            try:
                for original in cases:
                    with self.subTest(original=original):
                        Path(host.LAYOUT).write_text(json.dumps(original), encoding="utf-8")
                        with urllib.request.urlopen(url, timeout=5) as response:
                            saved = json.load(response)
                        revision = saved.pop("layoutRevision")
                        self.assertEqual(saved, host.migrate_layout(original))
                        active = saved["pages"][-1]["id"]
                        activate = urllib.request.Request(
                            url.removesuffix("/layout") + "/pages/active",
                            json.dumps({"id": active}).encode(), method="POST")
                        with urllib.request.urlopen(activate, timeout=5) as response:
                            self.assertEqual(json.load(response)["activePage"], active)
                        with urllib.request.urlopen(url, timeout=5) as response:
                            self.assertEqual(json.load(response)["layoutRevision"], revision)
                        saved["activePage"] = active
                        saved["pages"][0]["name"] = "已编辑"
                        req = urllib.request.Request(
                            url, json.dumps(dict(saved, layoutRevision="client-supplied")).encode(), method="PUT")
                        with urllib.request.urlopen(req, timeout=5) as response:
                            result = json.load(response)
                        self.assertTrue(result["ok"])
                        self.assertNotEqual(result["layoutRevision"], revision)
                        self.assertNotEqual(result["layoutRevision"], "client-supplied")
                        with urllib.request.urlopen(url, timeout=5) as response:
                            self.assertEqual(json.load(response), dict(saved, layoutRevision=result["layoutRevision"]))
            finally:
                server.shutdown()
                worker.join()
