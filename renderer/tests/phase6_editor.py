"""Exercise the real editor and Host with private state and loopback services."""

from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from PIL import Image
from playwright.sync_api import expect, sync_playwright

from launch_cli import ROOT, listen
from preview_http import check_headers, host_request, request, wait_until

NOTE = {"id": "note", "type": "note", "cell": [0, 0, 2, 1],
        "config": {"text": "旧布局保留"}}
LEGACY = {"widgets": [NOTE], "theme": {"bg": "#172538", "card": "#bad", "line": "#2a2c34"}}
DEFAULT_BG = "#141519"
FOREST_BG = "#101c19"


@contextmanager
def services(binary, home, host_port, preview_port):
    base = f"http://127.0.0.1:{host_port}"
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "no_proxy": "127.0.0.1"}
    with (home / "services.log").open("a") as log:
        host = subprocess.Popen([
            sys.executable, ROOT / "panel/host.py", "--host", "127.0.0.1",
            "--port", str(host_port), "--preview-port", str(preview_port), "--no-device",
        ], env=env, stdout=log, stderr=log)
        renderer = None
        try:
            wait_until(lambda: host_request(base, "/api/health"), lambda health: health["no_device"])
            renderer = subprocess.Popen([
                binary, "--host", base, "--preview-bind", "127.0.0.1",
                "--preview-port", str(preview_port), "--notify-sound", "off",
            ], env=env, stdout=log, stderr=log)
            yield
            assert host_request(base, "/api/health")["push_age"] is None
        finally:
            for process in (renderer, host):
                if process is None:
                    continue
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def settings(page):
    return page.request.get("/api/layout").json()


def save_theme(page):
    with page.expect_response(lambda response: response.url.endswith("/api/layout")
                              and response.request.method == "PUT") as saved:
        page.locator("#theme-save").click()
    assert saved.value.ok
    expect(page.locator("#theme-status")).to_have_text("已应用")


def check_skia(page, preview, color, output):
    current = settings(page)
    revision = current["layoutRevision"]
    _, headers, png = wait_until(
        lambda: request(preview, page="main", revision=revision),
        lambda result: result[0] == 200,
    )
    check_headers(headers, "main", revision)
    with Image.open(BytesIO(png)) as image:
        assert image.convert("RGB").getpixel((700, 1000)) == tuple(bytes.fromhex(color[1:]))
    output.write_bytes(png)


def editor_context(browser, base, external, errors):
    context = browser.new_context(base_url=base, viewport={"width": 1330, "height": 1050},
                                  service_workers="block")

    def local_only(route):
        if route.request.url.startswith(base + "/"):
            route.continue_()
        else:
            external.append(route.request.url)
            route.abort()

    context.route("**/*", local_only)
    page = context.new_page()
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(base)
    page.wait_for_function("window.__cs80")
    return context, page


def exercise_editor(binary, output):
    with listen() as host_sock, listen() as preview_sock:
        host_port, preview_port = (sock.getsockname()[1] for sock in (host_sock, preview_sock))
    base, preview = (f"http://127.0.0.1:{port}" for port in (host_port, preview_port))
    external, errors = [], []
    with tempfile.TemporaryDirectory(prefix="cs80-editor-") as tmp, sync_playwright() as playwright:
        home = Path(tmp)
        layout_file = home / ".cs80_panel/layout.json"
        layout_file.parent.mkdir()
        layout_file.write_text(json.dumps(LEGACY), encoding="utf-8")
        browser = playwright.chromium.launch()
        try:
            with services(binary, home, host_port, preview_port):
                context, page = editor_context(browser, base, external, errors)
                expect(page.locator("#grid")).to_have_css("background-color", "rgb(23, 37, 56)")
                assert settings(page)["pages"][0]["widgets"] == [NOTE]
                check_skia(page, preview, "#172538", output / "editor-legacy-skia.png")

                page.locator("#theme-preset").select_option("forest")
                expect(page.locator("#theme-board-preview")).to_be_visible()
                assert page.locator("#theme-board-preview").evaluate(
                    "canvas => [...canvas.getContext('2d').getImageData(700, 1000, 1, 1).data]"
                ) == [16, 28, 25, 255]
                assert settings(page)["theme"] == LEGACY["theme"]
                page.screenshot(path=output / "editor-theme-preview.png")
                page.locator("#theme-cancel").click()
                expect(page.locator("#theme-board-preview")).to_be_hidden()
                page.locator("#theme-controls summary").click()
                page.locator('#theme-colors [data-color="bg"]').fill("#203050")
                expect(page.locator("#theme-status")).to_have_text("正在预览 · 保存后应用")
                assert settings(page)["theme"] == LEGACY["theme"]
                page.locator("#theme-controls summary").click()
                page.locator("#theme-preset").select_option("forest")
                save_theme(page)
                expect(page.locator("#grid")).to_have_css("background-color", "rgb(16, 28, 25)")
                check_skia(page, preview, FOREST_BG, output / "editor-forest-skia.png")

                search = page.locator("#catalog-search")
                search.fill("no matching component")
                expect(page.locator("#palette")).to_have_text("未找到组件")
                search.fill("离线 uptime")
                expect(page.locator("#palette button")).to_have_count(1)
                page.locator('#palette button[data-type="local_uptime"]').click()
                expect(page.locator("#catalog-preview")).to_be_visible()
                assert settings(page)["pages"][0]["widgets"] == [NOTE]
                page.screenshot(path=output / "editor-catalog-preview.png")
                page.locator("#catalog-add").click()
                page.wait_for_function("""() => Object.values(window.__cs80.state.data)
                                          .some(data => Number.isInteger(data.seconds))""")
                with page.expect_request("**/api/data/local_uptime") as refresh:
                    page.locator('[data-act="refresh"]').click()
                assert refresh.value.method == "GET"
                page.locator('[data-cfg="unit"]').select_option("min")
                title = page.locator('[data-cfg="title"]')
                with page.expect_response(lambda response: response.url.endswith("/api/layout")
                                          and response.request.method == "PUT"
                                          and "阶段六示例" in response.request.post_data) as saved:
                    title.fill("阶段六示例")
                    title.press("Tab")
                assert saved.value.ok
                assert settings(page)["pages"][0]["widgets"][1]["config"] == {"unit": "min", "title": "阶段六示例"}
                context.close()

            # Restart both services and recreate the browser context without cached state.
            with services(binary, home, host_port, preview_port):
                context, page = editor_context(browser, base, external, errors)
                expect(page.locator("#theme-preset")).to_have_value("forest")
                page.locator('.tile[data-id^="local_uptime-"] .tile-hit').click()
                expect(page.locator('[data-cfg="unit"]')).to_have_value("min")
                expect(page.locator('[data-cfg="title"]')).to_have_value("阶段六示例")
                page.wait_for_function("""() => Object.values(window.__cs80.state.data)
                                          .some(data => Number.isInteger(data.seconds))""")
                page.screenshot(path=output / "editor-reopened.png")
                before = settings(page)
                page.locator("#theme-reset").click()
                save_theme(page)
                assert settings(page)["pages"] == before["pages"]
                assert settings(page)["theme"]["bg"] == DEFAULT_BG
                check_skia(page, preview, DEFAULT_BG, output / "editor-restored-skia.png")
                page.reload()
                expect(page.locator("#theme-preset")).to_have_value("default")
                expect(page.locator("#grid")).to_have_css("background-color", "rgb(20, 21, 25)")
                context.close()
        finally:
            browser.close()
    assert not external, external
    assert not errors, errors
    return {"legacy_layout": "passed", "draft_save_restart_restore": "passed",
            "catalog_search_preview_add_config_refresh": "passed", "external_requests": len(external),
            "canvas_and_live_skia_background": "passed"}
