"""无设备取数回归：python3 -m unittest discover -s panel -p test_data_cache.py -v"""
import json
import threading
import unittest
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from unittest.mock import patch

import host


class DataCacheTest(unittest.TestCase):
    def test_http_requests_share_slow_fetches_and_bound_cache(self):
        cache = host.Cache(max_entries=8, max_inflight=4, wait=3)
        release = threading.Event()
        saturated = threading.Event()
        lock = threading.Lock()
        calls = []
        active = peak = 0

        def weather(city):
            nonlocal active, peak
            with lock:
                calls.append(city)
                active += 1
                peak = max(peak, active)
                if active == 4:
                    saturated.set()
            try:
                if city.startswith("slow-") and not release.wait(5):
                    raise TimeoutError("slow source was not released")
                return {"city": city}
            finally:
                with lock:
                    active -= 1

        def read(city):
            path = "/api/data/weather?" + urllib.parse.urlencode({"city": city})
            with urllib.request.urlopen(base + path, timeout=5) as res:
                return json.load(res)

        with patch.multiple(host, CACHE=cache, weather=weather):
            with ThreadingHTTPServer(("127.0.0.1", 0), host.Handler) as server:
                base = "http://127.0.0.1:%d" % server.server_port
                serving = threading.Thread(target=server.serve_forever)
                serving.start()
                try:
                    with ThreadPoolExecutor(max_workers=5) as peers:
                        try:
                            slow = [peers.submit(read, "slow-%d" % i) for i in range(4)]
                            self.assertTrue(saturated.wait(3))
                            duplicate = peers.submit(read, "slow-0")
                            for i in range(40):
                                value = read("discard-%d" % i)
                                self.assertTrue(value["stale"])
                                self.assertNotIn("fetchedAt", value)
                            self.assertEqual(len(cache.inflight), 4)
                        finally:
                            release.set()
                        initial = slow[0].result()
                        self.assertEqual(duplicate.result(), initial)
                    self.assertEqual(read("slow-0"), initial)
                    self.assertIsInstance(initial["fetchedAt"], int)
                    for i in range(40):
                        self.assertFalse(read("new-%d" % i)["stale"])
                        self.assertLessEqual(len(cache.items), 8)
                    self.assertEqual(len(cache.items), 8)
                    self.assertFalse(cache.inflight)
                    self.assertEqual(calls.count("slow-0"), 1)
                    self.assertEqual(len(calls), 44)
                    self.assertEqual(peak, 4)
                finally:
                    server.shutdown()
                    serving.join()

    def test_failed_refresh_keeps_the_source_timestamp_and_retries(self):
        cache = host.Cache()
        with patch.object(host.time, "monotonic", side_effect=[10, 12, 12, 13, 15, 15]):
            self.assertEqual(cache.get("k", 90, lambda: {"x": 1, "fetchedAt": 123})["fetchedAt"], 123)
            def timeout():
                raise TimeoutError("source timed out")
            stale = cache.get("k", 1, timeout)
            self.assertEqual(stale, {"x": 1, "fetchedAt": 123, "stale": True})
            self.assertIs(cache.get("k", 90, lambda: self.fail("failure cooldown")), stale)
            self.assertEqual(cache.get("k", 90, lambda: {"x": 2, "fetchedAt": 456}),
                             {"x": 2, "fetchedAt": 456, "stale": False})
        self.assertNotIn("fetchedAt", cache.get("missing", 60, timeout))

    def test_waiter_timeout_does_not_start_a_duplicate(self):
        cache = host.Cache(wait=0.02)
        started = threading.Event()
        release = threading.Event()

        def slow():
            started.set()
            if not release.wait(3):
                raise TimeoutError("slow source was not released")
            return {"value": 1, "fetchedAt": 123}

        with ThreadPoolExecutor(max_workers=1) as peer:
            leader = peer.submit(cache.get, "key", 90, slow)
            try:
                self.assertTrue(started.wait(3))
                waiter = cache.get("key", 90, lambda: self.fail("duplicated in-flight fetch"))
                self.assertTrue(waiter["stale"])
                self.assertNotIn("fetchedAt", waiter)
            finally:
                release.set()
            self.assertEqual(leader.result()["fetchedAt"], 123)
        self.assertEqual(cache.get("key", 90, lambda: self.fail("expected cache hit"))["fetchedAt"], 123)

    def test_news_and_portfolio_reuse_source_data_across_queries(self):
        source_cache = host.Cache()
        news_sources = {
            "a": lambda: [{"title": "A"}],
            "b": lambda: [{"title": "B"}],
        }
        with patch.multiple(host, SOURCE_CACHE=source_cache, NEWS=news_sources), \
                patch.object(host, "stock", return_value={"price": 42, "fetchedAt": 2000}) as quote, \
                patch.object(host, "minute", return_value={"points": [["09:30", 42]], "fetchedAt": 1000}) as minute:
            initial = host.news("a")
            both = host.news("a,b,a")
            self.assertEqual(initial["fetchedAt"], both["fetchedAt"])
            self.assertEqual(both["a"], initial["a"])
            initial = host.portfolio("abc")
            self.assertEqual(initial["items"][0]["fetchedAt"], 1000)
            self.assertEqual(initial["fetchedAt"], 1000)
            self.assertEqual(host.portfolio("abc,xyz")["fetchedAt"], 1000)
            self.assertEqual(quote.call_count, 2)
            self.assertEqual(minute.call_count, 2)


if __name__ == "__main__":
    unittest.main()
