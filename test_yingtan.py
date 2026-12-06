import http.client
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from unittest.mock import patch

from yingtan import Spider, _NxDissect


class LoopbackProxyTest(unittest.TestCase):
    block = _NxDissect.BLOCK
    payload = b"\x1a\x45\xdf\xa3" + bytes(range(251)) * 6200
    prefix = b"\x89PNG\r\n\x1a\n"
    body = prefix + payload

    def setUp(self):
        test = self
        self.upstream_ranges = []
        self.mode = "exact"

        class Origin(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                start, end = self.headers["Range"].removeprefix("bytes=").split("-")
                start, end = int(start), min(int(end), len(test.body) - 1)
                test.upstream_ranges.append((start, end))
                data = test.body[start:end + 1]
                if test.mode == "ignored":
                    self.send_response(200)
                else:
                    self.send_response(206)
                    first = start + 1 if test.mode == "misaligned" else start
                    self.send_header("Content-Range", f"bytes {first}-{end}/{len(test.body)}")
                    if test.mode == "encoded":
                        self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if test.mode == "truncated" and start >= test.block:
                    data = data[:-10]
                self.wfile.write(data)

        self.origin = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        self.thread = threading.Thread(target=self.origin.serve_forever, daemon=True)
        self.thread.start()
        self.origin_url = f"http://127.0.0.1:{self.origin.server_port}/disguised.mp4"
        self.proxy = _NxDissect(3)

    def tearDown(self):
        self.proxy.close()
        self.origin.shutdown()
        self.origin.server_close()
        self.thread.join()

    def request(self, url, range_=None, method="GET"):
        headers = {} if range_ is None else {"Range": range_}
        with urlopen(Request(url, headers=headers, method=method), timeout=5) as response:
            return response.status, response.headers, response.read()

    def test_short_range_does_not_poison_following_read(self):
        url = self.proxy.register(self.origin_url)
        self.assertEqual(self.request(url, "bytes=0-7")[2], self.payload[:8])
        self.assertEqual(self.request(url, "bytes=0-65535")[2], self.payload[:65536])
        self.assertEqual(self.upstream_ranges.count((len(self.prefix), self.block + len(self.prefix) - 1)), 1)

    def test_removes_prefix_and_serves_closed_open_and_suffix_ranges(self):
        url = self.proxy.register(self.origin_url)
        for first, last, value in (
                (self.block - 9, self.block + 7, f"bytes={self.block - 9}-{self.block + 7}"),
                (self.block, len(self.payload) - 1, f"bytes={self.block}-"),
                (len(self.payload) - 19, len(self.payload) - 1, "bytes=-19")):
            with self.subTest(value=value):
                status, headers, body = self.request(url, value)
                self.assertEqual(status, 206)
                self.assertEqual(headers["Content-Type"], "video/x-matroska")
                self.assertEqual(headers["Content-Range"], f"bytes {first}-{last}/{len(self.payload)}")
                self.assertEqual(body, self.payload[first:last + 1])
        self.assertEqual(self.request(url)[2], self.payload)

    def test_head_and_unsatisfiable_ranges(self):
        url = self.proxy.register(self.origin_url)
        status, headers, body = self.request(url, method="HEAD")
        self.assertEqual((status, headers["Content-Length"], body), (200, str(len(self.payload)), b""))
        for value in ("bytes=9-8", f"bytes={len(self.payload)}-", "bytes=-0", "bytes=0-1,2-3"):
            with self.subTest(value=value), self.assertRaises(HTTPError) as error:
                self.request(url, value)
            with error.exception as response:
                self.assertEqual(response.code, 416)
                self.assertEqual(response.headers["Content-Range"], f"bytes */{len(self.payload)}")
        self.assertEqual(len(self.upstream_ranges), 1)

    def test_origin_probes_must_return_exact_identity_ranges(self):
        for mode in ("ignored", "misaligned", "encoded"):
            with self.subTest(mode=mode):
                self.mode = mode
                self.assertEqual(self.proxy.register(self.origin_url), "")

    def test_bad_first_block_returns_502_and_never_enters_cache(self):
        url = self.proxy.register(self.origin_url)
        for mode in ("ignored", "misaligned", "encoded", "truncated"):
            self.mode = mode
            with self.subTest(mode=mode), self.assertRaises(HTTPError) as error:
                self.request(url, f"bytes={self.block}-{self.block + 16}")
            with error.exception as response:
                self.assertEqual(response.code, 502)
        self.mode = "exact"
        self.assertEqual(self.request(url, f"bytes={self.block}-{self.block + 16}")[2],
                         self.payload[self.block:self.block + 17])

    def test_bad_later_block_closes_the_body_without_writing_another_status(self):
        url = self.proxy.register(self.origin_url)
        self.mode = "truncated"
        with self.assertRaises(http.client.IncompleteRead) as error:
            self.request(url, f"bytes=0-{self.block + 16}")
        self.assertEqual(error.exception.partial, self.payload[:self.block])


class PreferredLineTest(unittest.TestCase):
    def test_configured_line_moves_first_when_available(self):
        spider = Spider()
        self.addCleanup(spider.destroy)
        url = "https://ym4kjx.lyyytv.cn/d/file/" + "a" * 32 + "/v.mp4"
        lines = [("联通云", "", [("第一集", url)]), ("移动云", "", [("第一集", url)])]
        with patch.object(spider, "_yt_cms", return_value={"data": {"vod_name": "样本"}}), \
                patch.object(spider, "_yt_web_lines", return_value=lines), \
                patch("yingtan._nx_resolve", return_value=""):
            spider.init("prefer_line=%E7%A7%BB%E5%8A%A8%E4%BA%91")
            order = spider.detailContent(["1"])["list"][0]["vod_play_from"].split("$$$")
            self.assertEqual(order, ["移动云", "联通云"])
            with patch.object(spider, "_yt_web_lines", return_value=lines[:1]):
                remaining = spider.detailContent(["1"])["list"][0]["vod_play_from"]
                self.assertEqual(remaining, "联通云")


if __name__ == "__main__":
    unittest.main()
