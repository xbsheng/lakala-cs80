"""No-device HTTP regression. Run with python3 renderer/tests/preview_http.py PATH_TO_RENDERER."""

import copy
import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode
from urllib.request import urlopen


def page(page_id, text):
    return {
        "id": page_id, "type": "grid", "widgets": [
            {"id": "note", "type": "note", "cell": [0, 0, 2, 1], "config": {"text": text}},
        ],
    }


FIRST, SECOND, THIRD = "first", "预览 + two", "third"
layout = {
    "version": 2, "layoutRevision": "r1", "activePage": FIRST,
    "pages": [page(FIRST, "FIRST"), page(SECOND, "SECOND"), page(THIRD, "THIRD")],
}


class Host(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps(layout if self.path == "/api/layout" else {}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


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
    global layout
    with ThreadingHTTPServer(("127.0.0.1", 0), Host) as host:
        worker = threading.Thread(target=host.serve_forever)
        worker.start()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        try:
            renderer = subprocess.Popen([
                binary, "--host", f"http://127.0.0.1:{host.server_port}",
                "--preview-bind", "127.0.0.1", "--preview-port", str(port), "--notify-sound", "off",
            ], stdout=subprocess.DEVNULL)
            try:
                wait_until(lambda: request(base), lambda result: result[0] == 200)
                for page_id in (SECOND, THIRD):
                    status, headers, _ = request(base, page=page_id, revision="r1")
                    assert status == 202
                    check_headers(headers, page_id, "r1")

                pngs = {}
                for page_id in (SECOND, THIRD, FIRST):
                    _, headers, png = wait_until(
                        lambda: request(base, page=page_id, revision="r1"), lambda result: result[0] == 200)
                    check_headers(headers, page_id, "r1")
                    assert png.startswith(b"\x89PNG\r\n\x1a\n")
                    pngs[page_id] = png
                assert len(set(pngs.values())) == 3

                # Alternating clients never change each other's PNG or the unqualified active preview.
                for page_id in (SECOND, FIRST, THIRD, SECOND, THIRD, FIRST):
                    status, headers, png = request(base, page=page_id, revision="r1")
                    assert status == 200 and png == pngs[page_id]
                    check_headers(headers, page_id, "r1")
                assert request(base)[2] == pngs[FIRST]
                assert request(base, page=SECOND)[0] == 400
                assert request(base, page="unknown", revision="r1")[0] == 404

                layout = dict(layout, activePage=SECOND)
                _, _, png = wait_until(
                    lambda: request(base),
                    lambda result: result[0] == 200 and result[1]["X-CS80-Preview-Page"] != FIRST)
                assert png == pngs[SECOND]

                updated = copy.deepcopy(layout)
                updated["layoutRevision"] = "r2"
                updated["pages"][1] = page(SECOND, "UPDATED")
                assert request(base, page=SECOND, revision="r2")[0] == 202
                layout = updated
                _, headers, png = wait_until(
                    lambda: request(base, page=SECOND, revision="r2"), lambda result: result[0] == 200)
                check_headers(headers, SECOND, "r2")
                assert png != pngs[SECOND]
                assert request(base, page=SECOND, revision="r1")[0] == 202
            finally:
                renderer.terminate()
                renderer.wait(timeout=5)
        finally:
            host.shutdown()
            worker.join()


if __name__ == "__main__":
    run(sys.argv[1])
    print("Preview HTTP regression passed")
