import gzip
import os
import random
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from wxalbum.http import FetchError, HttpClient, detect_block_page, image_ext

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 200


class _Handler(BaseHTTPRequestHandler):
    hits: dict[str, int] = {}

    def log_message(self, *args):  # 静音
        pass

    def do_GET(self):
        path = self.path
        _Handler.hits[path] = _Handler.hits.get(path, 0) + 1
        if path == "/truncated":
            if _Handler.hits[path] == 1:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(10000))  # 实际只发一点，模拟 IncompleteRead
                self.end_headers()
                self.wfile.write(b"partial")
                self.wfile.flush()
                return
            self._send(200, "text/html; charset=utf-8", b"hello retry")
        elif path == "/flaky":
            if _Handler.hits[path] <= 2:
                self._send(500, "text/plain", b"boom")
            else:
                self._send(200, "text/plain", b"third time lucky")
        elif path == "/missing":
            self._send(404, "text/plain", b"nope")
        elif path == "/gzip":
            body = gzip.compress("<p>压缩正文</p>".encode("utf-8"))
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/img.png":
            self._send(200, "image/png", PNG)
        elif path == "/octet":
            self._send(200, "application/octet-stream", JPG)  # 魔数兜底
        elif path == "/notimg":
            self._send(200, "text/html", b"<html>block page</html>" * 10)
        else:
            self._send(404, "text/plain", b"?")

    def _send(self, code: int, ctype: str, body: bytes):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        _Handler.hits.clear()
        self.client = HttpClient(timeout=10, retries=3, backoff=0.01, log=lambda *a: None)
        os.environ.pop("NO_PROXY", None)

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def test_incomplete_read_is_retried(self):
        self.assertEqual(self.client.get_text(self.url("/truncated")), "hello retry")
        self.assertEqual(_Handler.hits["/truncated"], 2)

    def test_5xx_is_retried(self):
        self.assertEqual(self.client.get_bytes(self.url("/flaky"))[0], b"third time lucky")
        self.assertEqual(_Handler.hits["/flaky"], 3)

    def test_404_not_retried(self):
        with self.assertRaises(FetchError):
            self.client.get_text(self.url("/missing"))
        self.assertEqual(_Handler.hits["/missing"], 1)

    def test_gzip_decoded(self):
        self.assertEqual(self.client.get_text(self.url("/gzip")), "<p>压缩正文</p>")

    def test_get_image(self):
        data, ext = self.client.get_image(self.url("/img.png"))
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(ext, "png")
        # Content-Type 不对时用魔数兜底
        data, ext = self.client.get_image(self.url("/octet"))
        self.assertEqual(ext, "jpg")

    def test_get_image_rejects_html(self):
        with self.assertRaises(FetchError):
            self.client.get_image(self.url("/notimg"))

    def test_exhausted_retries_raise(self):
        c = HttpClient(timeout=1, retries=2, backoff=0.01, log=lambda *a: None)
        with self.assertRaises(FetchError):
            c.get_text(self.url("/flaky"))  # 2 次都是 500
        self.assertEqual(_Handler.hits["/flaky"], 2)


class HelpersTest(unittest.TestCase):
    def test_detect_block_page(self):
        self.assertEqual(detect_block_page("<html>当前环境异常，完成验证后即可继续访问</html>"), "环境异常")
        self.assertIsNone(detect_block_page("<html><body>正常文章</body></html>"))
        # 只检查页面头部 20000 字符
        self.assertIsNone(detect_block_page("x" * 30000 + "环境异常"))

    def test_image_ext(self):
        self.assertEqual(image_ext("image/png", PNG), "png")
        self.assertEqual(image_ext("image/jpeg", JPG), "jpg")
        self.assertEqual(image_ext("application/octet-stream", b"RIFFxxxxWEBP" + b"0" * 50), "webp")
        self.assertEqual(image_ext("", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"), "svg")
        self.assertEqual(image_ext("image/gif", b"GIF89a" + b"0" * 50), "gif")
        self.assertEqual(image_ext("image/jpeg", b"???"), "jpg")
        self.assertEqual(image_ext("", b"???", "https://x/y?wx_fmt=webp"), "webp")


if __name__ == "__main__":
    unittest.main()
