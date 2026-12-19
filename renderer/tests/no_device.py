"""Run the no-device suite and save Canvas/Skia comparison artifacts."""

import argparse
import base64
from contextlib import contextmanager
from datetime import datetime
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from typing import NamedTuple
from urllib.parse import parse_qs, urlsplit

from PIL import Image, ImageChops, ImageFilter, ImageStat
from playwright.sync_api import sync_playwright
from phase6_editor import exercise_editor

ROOT = Path(__file__).resolve().parents[2]
TESTS = Path(__file__).resolve().parent
WEB = ROOT / "panel/web"
AT = "2025-02-18T10:28:12+08:00"
ZONE = "Asia/Shanghai"
STAMP = int(datetime.fromisoformat(AT).timestamp()) * 1000 - 5000
FONT_SHA256 = "2c76254f6fc379fddfce0a7e84fb5385bb135d3e399294f6eeb6680d0365b74b"
SIZE = (800, 1280)
ASSET_TYPES = {".js": "text/javascript; charset=utf-8", ".png": "image/png",
               ".svg": "image/svg+xml", ".json": "application/json"}
LONG_CN = "这是一条用于验证窄组件裁切和长中文排版的固定测试标题" * 5


def widget(widget_id, kind, cell, **config):
    return {"id": widget_id, "type": kind, "cell": cell, "config": config}


GRID = {"id": "grid", "type": "grid", "widgets": [
    widget("clock", "clock", [0, 0, 2, 1], font="lcd"),
    widget("note", "note", [2, 0, 3, 2], title="便签", text=LONG_CN),
    widget("news", "news", [0, 2, 2, 2], sources=["baidu", "weibo"], rotate="12"),
]}
STOCK = {"id": "stock", "type": "rust", "page": "stock",
         "config": {"symbols": "sh600001,sz000001", "title": "固定自选股"}}
EMPTY = {**STOCK, "id": "empty", "config": {"symbols": "sh000001", "title": "空自选股"}}
NOTIFICATION = {"id": "notification", "type": "grid", "widgets": [
    widget("note", "note", [0, 2, 3, 2], title="便签", text="通知下方的页面内容"),
]}
NEWS = {"fetchedAt": STAMP, "baidu": [{"title": LONG_CN, "hot": 12345}],
        "weibo": [{"title": "第二个来源 " + LONG_CN, "hot": 9832}]}
UPTIME = {"fetchedAt": STAMP, "seconds": 780}
UPTIME_PAGE = {"id": "themed", "type": "grid", "widgets": [
    widget("uptime", "local_uptime", [0, 0, 2, 1], unit="min"),
]}
PARTIAL_THEME = {"bg": "#172538", "card": "#bad", "accent": None}
PRESETS = json.loads((WEB / "themes.json").read_text())


def quote(symbol, name, previous, delta):
    return {"symbol": symbol, "name": name, "price": previous + delta, "prev": previous,
            "preClose": previous, "pct": delta * 100 / previous, "source": "fixture",
            "points": [[f"{9 + (30 + i) // 60:02}:{(30 + i) % 60:02}",
                        previous + delta * ((i % 13) - 2) / 10] for i in range(75)]}


PORTFOLIO = {"fetchedAt": STAMP, "source": "fixture", "items": [
    quote("sh600001", "合成上涨标的", 100, 2.45), quote("sz000001", "合成下跌标的", 30, -0.69),
]}
DATA = {
    ("weather", "city", "北京"): {"fetchedAt": STAMP, "temp": 18},
    ("news", "sources", "baidu,weibo"): NEWS,
    ("portfolio", "symbols", "sh600001,sz000001"): PORTFOLIO,
    ("portfolio", "symbols", "sh000001"): {"fetchedAt": STAMP, "items": []},
    ("local_uptime", None, None): UPTIME,
}


def layout(page, theme=None):
    result = {"version": 2, "activePage": page["id"], "pages": [page]}
    if theme is not None:
        result["theme"] = theme
    return result


class FixtureHost(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, content, mime):
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            return self.reply(b'<!doctype html><meta charset="utf-8"><title>CS80 fixture</title>',
                              "text/html; charset=utf-8")
        if url.path == "/api/layout":
            value = layout(self.server.page, self.server.theme)
        elif url.path == "/api/screensaver":
            value = {"saver": {"playing": False}}
        elif url.path.startswith("/api/data/"):
            query = parse_qs(url.query)
            for (kind, key, expected), fixture in DATA.items():
                if url.path == f"/api/data/{kind}" and query == ({key: [expected]} if key else {}):
                    self.server.requested.set()
                    if not self.server.release.wait(10):
                        return self.send_error(504, "fixture response held too long")
                    value = fixture
                    break
            else:
                self.server.unexpected.append(self.path)
                return self.send_error(404, "unexpected fixture request")
        elif url.path == "/fixture-font.otf":
            return self.reply(self.server.font, "font/otf")
        else:
            if url.path == "/canvas_snapshot.mjs":
                return self.reply((TESTS / "canvas_snapshot.mjs").read_bytes(), "text/javascript; charset=utf-8")
            path = (WEB / url.path.lstrip("/")).resolve()
            mime = ASSET_TYPES.get(path.suffix)
            if mime and path.is_relative_to(WEB) and path.is_file():
                return self.reply(path.read_bytes(), mime)
            self.server.unexpected.append(self.path)
            return self.send_error(404)
        self.reply(json.dumps(value).encode(), "application/json")


@contextmanager
def fixture_host(font):
    with ThreadingHTTPServer(("127.0.0.1", 0), FixtureHost) as server:
        server.font = font.read_bytes()
        if hashlib.sha256(server.font).hexdigest() != FONT_SHA256:
            raise ValueError("Expected the pinned NotoSansCJKsc-Regular.otf (see renderer/README.md)")
        server.requested = threading.Event()
        server.release = threading.Event()
        server.unexpected = []
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.release.set()
            server.shutdown()
            thread.join()


def capture_skia(binary, font, out, server, base, page, needs_data, banner=False):
    env = {**os.environ, "TZ": ZONE}
    env.pop("CS80_NOTIFY_DEMO", None)
    if banner:
        env["CS80_NOTIFY_DEMO"] = "1"
    server.page = page
    server.requested.clear()
    server.release.clear()
    with tempfile.TemporaryDirectory() as tmp:
        layout_file = Path(tmp) / "layout.json"
        layout_file.write_text(json.dumps(layout(page, server.theme)), encoding="utf-8")
        capture = Path(tmp) / "capture.png"
        command = [binary, "--host", base, "--layout", layout_file, "--once", "--wait-data",
                   "--at", AT, "--font-file", font, "--notify-sound", "off", "--out", capture]
        with subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True) as process:
            try:
                if needs_data:
                    if not server.requested.wait(5):
                        raise AssertionError("Skia did not request its fixture data")
                    try:
                        completed, _ = process.communicate(timeout=0.2)
                    except subprocess.TimeoutExpired:
                        if capture.exists():
                            raise AssertionError("Skia wrote a screenshot while the data response was held")
                    else:
                        raise AssertionError(f"Skia exited before the data response: {completed}")
                server.release.set()
                log, _ = process.communicate(timeout=12)
                if process.returncode != 0:
                    raise RuntimeError(log)
                out.write_bytes(capture.read_bytes())
            finally:
                server.release.set()
                if process.poll() is None:
                    process.kill()


def capture_canvas(browser, out, server, base, page, targets):
    if page["type"] == "rust":
        page = {**page, "type": "custom", "module": "pages/stock.js"}
    server.page = page
    context = browser.new_context(timezone_id=ZONE, locale="zh-CN", service_workers="block")
    errors = []
    try:
        context.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base + "/")
                      else route.abort())
        tab = context.new_page()
        tab.on("pageerror", lambda error: errors.append(str(error)))
        tab.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
        tab.clock.set_fixed_time(datetime.fromisoformat(AT))
        tab.goto(base)
        png = tab.evaluate("async ids => (await import('/canvas_snapshot.mjs')).snapshot(ids)", targets)
        if errors:
            raise AssertionError(f"Canvas errors: {errors}; unexpected requests: {server.unexpected}")
        out.write_bytes(base64.b64decode(png))
    finally:
        context.close()


class Region(NamedTuple):
    bounds: tuple[int, int, int, int]
    mae_limit: float
    percent_limit: float
    skia_dy: int = 0


# Each meaningful region has its own ceiling, in 8-bit channel units and in
# % pixels. The fixture font's 34 px note body sits 10 px lower in Skia.
# Keep that offset fixed so a new baseline shift still fails the comparison.
REGIONS = {
    "grid": {
        "clock": Region((0, 0, 320, 160), 1.5, 1),
        "note-header": Region((320, 0, 800, 52), 2, 2),
        "long-note": Region((342, 55, 780, 299), 4, 5, skia_dy=10),
        "long-news": Region((0, 320, 320, 640), 2, 2),
        "below-clock": Region((0, 160, 320, 320), 0, 0),
        "beside-news": Region((320, 320, 800, 640), 0, 0),
        "below-grid": Region((0, 640, 800, 1280), 0, 0),
    },
    "stock": {
        "header": Region((30, 24, 770, 88), 3, 5),
        "price": Region((58, 110, 745, 275), 10, 15),
        "chart": Region((60, 275, 740, 505), 0.75, 1),
        "row": Region((30, 536, 770, 664), 11, 9),
        "footer": Region((30, 1215, 770, 1275), 3, 4),
        "below-rows": Region((0, 665, 800, 1215), 0, 0),
    },
    "empty": {
        "header": Region((30, 24, 770, 88), 3, 5),
        "empty-message": Region((30, 99, 175, 144), 7, 12),
        "no-quotes": Region((0, 145, 800, 1280), 0, 0),
    },
    "notification": {"underlying-note": Region((0, 320, 480, 640), 5, 8),
                     "underlying-background": Region((0, 640, 800, 1280), 0, 0)},
    "themed": {"uptime": Region((0, 0, 320, 160), 8, 9),
               "outside-card": Region((320, 0, 800, 1280), 0, 0)},
    "partial-theme": {"uptime": Region((0, 0, 320, 160), 8, 9),
                      "outside-card": Region((320, 0, 800, 1280), 0, 0)},
}

# Require visible foreground in small, content-specific boxes in both images.
# This also catches the case where both renderers display a placeholder or no text.
INK = {
    "grid": {
        "clock-digits": ((10, 35, 310, 127), 2500),
        "note-body": ((340, 55, 780, 285), 20000),
        "news-headline": ((25, 365, 295, 490), 900),
    },
    "stock": {"price": ((60, 152, 420, 248), 2700), "chart": ((60, 275, 420, 500), 9000),
              "row": ((48, 550, 752, 644), 3500)},
    "empty": {"message": ((36, 99, 175, 144), 320)},
    "notification": {"note": ((23, 365, 463, 450), 2800)},
    "themed": {"uptime": ((10, 51, 140, 145), 800)},
    "partial-theme": {"uptime": ((10, 51, 140, 145), 800)},
}


def rgb(path):
    with Image.open(path) as image:
        if image.size != SIZE:
            raise AssertionError(f"{path.name}: expected {SIZE}, got {image.size}")
        return image.convert("RGB")


def count_ink(image, bounds):
    # All fixture backgrounds and cards are darker than luma 60.
    return sum(image.crop(bounds).convert("L").histogram()[60:])


def save_diff(left, right, out):
    delta = ImageChops.difference(left, right)
    delta.point([min(255, level * 4) for level in range(256)] * 3).save(out)
    return delta


def compare(case, canvas, skia, directory, report, failures):
    save_diff(canvas, skia, directory / f"{case}-diff.png")
    report[case] = {"regions": {}, "ink": {}}
    for name, (bounds, mae_limit, percent_limit, skia_dy) in REGIONS[case].items():
        # Blur only within the region so a permitted adjacent region cannot bleed into it.
        a = canvas.crop(bounds).filter(ImageFilter.GaussianBlur(1.5))
        left, top, right, bottom = bounds
        b = skia.crop((left, top + skia_dy, right, bottom + skia_dy)).filter(ImageFilter.GaussianBlur(1.5))
        delta = ImageChops.difference(a, b)
        r, g, blue = delta.split()
        worst = ImageChops.lighter(ImageChops.lighter(r, g), blue)
        mae = sum(ImageStat.Stat(delta).mean) / 3
        percent = 100 * sum(worst.histogram()[25:]) / (delta.width * delta.height)
        if mae > mae_limit or percent > percent_limit:
            failures.append(f"{case}/{name}: MAE {mae:.3f}/{mae_limit}, changed {percent:.3f}%/{percent_limit}%")
        report[case]["regions"][name] = {"bounds": bounds, "skia_dy": skia_dy,
                                         "mean_abs_rgb": round(mae, 5), "over_24_percent": round(percent, 5),
                                         "limits": [mae_limit, percent_limit]}
    for name, (bounds, minimum) in INK[case].items():
        counts = [count_ink(image, bounds) for image in (canvas, skia)]
        report[case]["ink"][name] = {"canvas": counts[0], "skia": counts[1], "min": minimum}
        if min(counts) < minimum:
            failures.append(f"{case}/{name}: expected at least {minimum} foreground pixels in both, got {counts}")


def check_banner(base, held, directory, report, failures):
    delta = save_diff(base, held, directory / "notification-overlay-diff.png")
    bounds = delta.getbbox()
    ink = {"title": count_ink(held, (55, 98, 740, 125)),
           "body": count_ink(held, (55, 128, 740, 158))}
    report["notification"]["overlay"] = {"bounds": bounds, "ink": ink}
    if (not bounds or bounds[0] < 18 or bounds[1] < 16 or bounds[2] > 782 or bounds[3] > 196
            or bounds[2] - bounds[0] < 735 or bounds[3] - bounds[1] < 145
            or ink["title"] < 2000 or ink["body"] < 900):
        failures.append(f"notification: unexpected banner bounds or text pixels: {bounds}, {ink}")


def screenshots(binary, font, directory):
    directory.mkdir(parents=True, exist_ok=True)
    report = {"time": AT, "timezone": ZONE, "font_sha256": FONT_SHA256}
    failures = []
    with fixture_host(font) as (server, base), sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        report["chromium"] = browser.version
        try:
            partial_page = {**UPTIME_PAGE, "id": "partial-theme"}
            for page, targets, theme in (
                (GRID, ["clock", "news"], None), (STOCK, ["stock"], None),
                (EMPTY, ["empty"], None), (NOTIFICATION, [], None),
                (UPTIME_PAGE, ["uptime"], PRESETS["forest"]),
                (partial_page, ["uptime"], PARTIAL_THEME),
            ):
                server.theme = theme
                case = page["id"]
                print(f"Capturing {case}", flush=True)
                skia_file = directory / f"{case}-skia.png"
                canvas_file = directory / f"{case}-canvas.png"
                capture_skia(binary, font, skia_file, server, base, page, bool(targets))
                capture_canvas(browser, canvas_file, server, base, page, targets)
                skia, canvas = rgb(skia_file), rgb(canvas_file)
                compare(case, canvas, skia, directory, report, failures)
                if case in ("themed", "partial-theme"):
                    colors = theme if case == "themed" else {**PRESETS["default"], "bg": theme["bg"]}
                    for name, image in (("Canvas", canvas), ("Skia", skia)):
                        for key, point in (("bg", (500, 500)), ("card", (315, 80))):
                            if image.getpixel(point) != tuple(bytes.fromhex(colors[key][1:])):
                                failures.append(f"{case} {name}: incorrect {key} pixel")
                        digits = image.crop((10, 51, 140, 145))
                        if tuple(bytes.fromhex(colors["accent"][1:])) not in digits.get_flattened_data():
                            failures.append(f"{case} {name}: missing accent in uptime digits")
                if page is NOTIFICATION:
                    held_file = directory / "notification-skia-held.png"
                    capture_skia(binary, font, held_file, server, base, page, False, banner=True)
                    check_banner(skia, rgb(held_file), directory, report, failures)
        finally:
            browser.close()
        failures.extend(f"unexpected fixture request {path}" for path in server.unexpected)
    report["editor"] = exercise_editor(binary, directory)
    report["failures"] = failures
    (directory / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Screenshot report: {directory / 'report.json'}", flush=True)
    if failures:
        raise AssertionError("\n".join(failures))


def check_snapshot_flags(binary, font):
    for mode in ([], ["--once", "--push"]):
        for flag in (["--wait-data"], ["--at", AT], ["--font-file", font]):
            result = subprocess.run([binary, "--host", "http://127.0.0.1:0", *mode, *flag],
                                    capture_output=True, text=True, timeout=5)
            if result.returncode == 0 or "require --once without --push" not in result.stderr:
                raise AssertionError(f"snapshot option {flag[0]} accepted with mode {mode}: {result.stderr}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--font", required=True, type=Path, help="pinned NotoSansCJKsc-Regular.otf")
    parser.add_argument("--out", required=True, type=Path, help="directory for PNGs and comparison report")
    args = parser.parse_args()
    cargo = ["--locked", "--features", "skia-safe/webp"]
    for action in ("test", "build"):
        subprocess.run(["cargo", action, *cargo], cwd=ROOT / "renderer", check=True)
    target = Path(os.environ.get("CARGO_TARGET_DIR", "target"))
    binary = (ROOT / "renderer" / target / "debug" / ("cs80-renderer.exe" if os.name == "nt"
                                                       else "cs80-renderer")).resolve()
    subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "panel"], cwd=ROOT, check=True)
    subprocess.run(["node", "--test", *sorted((ROOT / "panel").glob("test_*.mjs"))], cwd=ROOT, check=True)
    subprocess.run([sys.executable, TESTS / "preview_http.py", binary], cwd=ROOT, check=True)
    if sys.platform in ("darwin", "linux"):
        subprocess.run([sys.executable, TESTS / "launch_cli.py", binary], cwd=ROOT, check=True)
        subprocess.run([sys.executable, TESTS / "web_build_http.py"], cwd=ROOT, check=True)
    check_snapshot_flags(binary, args.font.resolve())
    screenshots(binary, args.font.resolve(), args.out.resolve())


if __name__ == "__main__":
    main()
