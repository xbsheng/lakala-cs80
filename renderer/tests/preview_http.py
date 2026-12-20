"""No-device HTTP regression. Run with python3 renderer/tests/preview_http.py PATH_TO_RENDERER."""

import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "panel"))
import host


def page(page_id, text):
    return {
        "id": page_id, "type": "grid", "widgets": [
            {"id": "note", "type": "note", "cell": [0, 0, 2, 1], "config": {"text": text}},
        ],
    }


FIRST, SECOND, THIRD = "first", "预览 + two", "third"
INITIAL_LAYOUT = {
    "version": 2, "activePage": FIRST,
    "pages": [page(FIRST, "FIRST"), page(SECOND, "SECOND"), page(THIRD, "THIRD")],
}


class Host(host.Handler):
    def do_GET(self):
        if self.path == "/api/layout":
            return super().do_GET()
        return self._send(200, {})

    def log_message(self, *_):
        pass


def host_request(base, path, method="GET", body=None):
    data = None if body is None else json.dumps(body).encode()
    request = Request(base + path, data=data, method=method, headers={"Content-Type": "application/json"})
    with urlopen(request, timeout=2) as response:
        return json.load(response)


def request(base, **params):
    try:
        response = urlopen(f"{base}/preview.png?{urlencode(params)}", timeout=2)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.headers, response.read()


def wait_until(call, ready):
    deadline = time.monotonic() + 10
    while True:
        try:
            result = call()
            if ready(result):
                return result
        except URLError:
            pass
        if time.monotonic() >= deadline:
            raise AssertionError("renderer did not reach the expected state")
        time.sleep(0.1)


def check_headers(headers, page_id, revision):
    assert unquote(headers["X-CS80-Preview-Page"]) == page_id
    assert headers["X-CS80-Layout-Revision"] == revision
    assert headers["Cache-Control"] == "no-store"


def run(binary):
    with tempfile.TemporaryDirectory(dir=ROOT) as tmp, \
            patch.object(host, "LAYOUT", str(Path(tmp) / "layout.json")), \
            host.ThreadingHTTPServer(("127.0.0.1", 0), Host) as server:
        host.save_layout(INITIAL_LAYOUT)
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        host_base = f"http://127.0.0.1:{server.server_port}"
        try:
            revision = host_request(host_base, "/api/layout")["layoutRevision"]
            renderer = subprocess.Popen([
                binary, "--host", host_base,
                "--preview-bind", "127.0.0.1", "--preview-port", str(port), "--notify-sound", "off",
            ], stdout=subprocess.DEVNULL)
            try:
                wait_until(lambda: request(base), lambda result: result[0] == 200)
                for page_id in (SECOND, THIRD):
                    status, headers, _ = request(base, page=page_id, revision=revision)
                    assert status == 202
                    check_headers(headers, page_id, revision)

                pngs = {}
                for page_id in (SECOND, THIRD, FIRST):
                    _, headers, png = wait_until(
                        lambda: request(base, page=page_id, revision=revision), lambda result: result[0] == 200)
                    check_headers(headers, page_id, revision)
                    assert png.startswith(b"\x89PNG\r\n\x1a\n")
                    pngs[page_id] = png
                assert len(set(pngs.values())) == 3
                assert request(base)[2] == pngs[FIRST]
                assert request(base, page=SECOND)[0] == 400
                assert request(base, page="unknown", revision=revision)[0] == 404

                switches = threading.Barrier(2, timeout=12)

                def switch_and_read(page_ids):
                    for page_id in page_ids:
                        assert host_request(host_base, "/api/pages/active", "POST", {"id": page_id})["activePage"] == page_id
                        switches.wait()

                        def matching_preview():
                            status, headers, png = request(base, page=page_id, revision=revision)
                            check_headers(headers, page_id, revision)
                            assert status in (200, 202)
                            if status == 200:
                                assert png == pngs[page_id]
                            return status

                        wait_until(matching_preview, lambda status: status == 200)

                # Both clients switch the device page while asking for their own page PNGs.
                with ThreadPoolExecutor(max_workers=2) as clients:
                    first = clients.submit(switch_and_read, (SECOND, FIRST, SECOND, THIRD))
                    second = clients.submit(switch_and_read, (THIRD, SECOND, THIRD, FIRST))
                    first.result()
                    second.result()

                host_request(host_base, "/api/pages/active", "POST", {"id": SECOND})
                updated = host_request(host_base, "/api/layout")
                assert updated["layoutRevision"] == revision
                _, _, png = wait_until(
                    lambda: request(base),
                    lambda result: result[0] == 200 and unquote(result[1]["X-CS80-Preview-Page"]) == SECOND)
                assert png == pngs[SECOND]

                updated["pages"][1] = page(SECOND, "UPDATED")
                next_revision = host_request(host_base, "/api/layout", "PUT", updated)["layoutRevision"]
                assert next_revision != revision
                _, headers, png = wait_until(
                    lambda: request(base, page=SECOND, revision=next_revision), lambda result: result[0] == 200)
                check_headers(headers, SECOND, next_revision)
                assert png != pngs[SECOND]
                assert request(base, page=SECOND, revision=revision)[0] == 202
            finally:
                renderer.terminate()
                renderer.wait(timeout=5)
        finally:
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    run(sys.argv[1])
    print("Preview HTTP regression passed")
