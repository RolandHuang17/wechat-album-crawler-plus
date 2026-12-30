"""HTTP 层：带重试的抓取、gzip 解压、验证页识别与人工协助过验证、图片下载。"""

from __future__ import annotations

import gzip
import http.client
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)

# 微信验证 / 限流页的特征词（只检查 HTML 头部，足够且快）
BLOCK_NEEDLES = [
    "环境异常",
    "访问过于频繁",
    "操作过于频繁",
    "请在微信客户端打开",
    "为了保护你的帐号安全",
    "verify",
    "captcha",
]

_EXT_BY_TYPE = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
    "image/bmp": "bmp",
}


class FetchError(Exception):
    """一次抓取在重试后仍然失败。"""


def detect_block_page(html: str) -> str | None:
    """命中验证页 / 限流页特征词时返回该词，否则 None。"""
    head = (html or "")[:20000]
    for needle in BLOCK_NEEDLES:
        if needle in head:
            return needle
    return None


def image_ext(content_type: str, data: bytes, url: str = "") -> str:
    """优先按文件魔数判断扩展名，其次 Content-Type，最后看 URL 的 wx_fmt 参数。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if b"<svg" in data[:300].lower():
        return "svg"
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype in _EXT_BY_TYPE:
        return _EXT_BY_TYPE[ctype]
    m = re.search(r"wx_fmt=([A-Za-z0-9]+)", url or "")
    if m:
        fmt = m.group(1).lower()
        return {"jpeg": "jpg"}.get(fmt, fmt)
    return "jpg"


class HttpClient:
    """极简抓取客户端：urllib + 重试 + gzip + 可选 Cookie。

    - 网络层异常（IncompleteRead / 超时 / 连接重置 / 5xx / 429）自动重试；
    - 4xx（除 408/429）视为不可重试，直接抛出 FetchError；
    - 文本请求默认发 Accept-Encoding: gzip，4MB 的微信文章页传输量能降到 1/5 左右。
    """

    def __init__(
        self,
        timeout: int = 30,
        retries: int = 3,
        cookie: str | None = None,
        backoff: float = 2.0,
        log=print,
    ) -> None:
        self.timeout = timeout
        self.retries = max(1, retries)
        self.cookie = cookie or None
        self.backoff = backoff
        self.log = log

    # ---- 底层请求
    def _headers(self, referer: str, accept: str) -> dict[str, str]:
        h = {
            "User-Agent": DEFAULT_UA,
            "Accept": accept,
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip",
            "Referer": referer,
        }
        if self.cookie:
            h["Cookie"] = self.cookie
        return h

    def _request(self, url: str, referer: str, accept: str) -> tuple[bytes, str]:
        req = urllib.request.Request(url, headers=self._headers(referer, accept))
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get_content_type() or ""
            if (resp.headers.get("Content-Encoding") or "").lower() == "gzip":
                raw = gzip.decompress(raw)
            return raw, ctype

    def _sleep(self, attempt: int) -> None:
        time.sleep(self.backoff * (attempt + 1) + random.uniform(0, 1))

    def get_bytes(self, url: str, referer: str = "https://mp.weixin.qq.com/", accept: str = "*/*") -> tuple[bytes, str]:
        """GET 任意资源，返回 (bytes, content_type)。重试耗尽抛 FetchError。"""
        last_err = "unknown error"
        for attempt in range(self.retries):
            try:
                return self._request(url, referer, accept)
            except urllib.error.HTTPError as exc:
                last_err = f"HTTP {exc.code}"
                if exc.code not in (408, 429) and exc.code < 500:
                    break  # 4xx 不重试
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, EOFError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < self.retries:
                self._sleep(attempt)
        raise FetchError(f"{last_err} ({url[:120]})")

    def get_text(self, url: str) -> str:
        """按 UTF-8 获取文本页面（默认带 gzip）。"""
        raw, _ = self.get_bytes(url, accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8")
        return raw.decode("utf-8", errors="replace")

    def get_image(self, url: str) -> tuple[bytes, str]:
        """下载图片并校验确实是图片，返回 (bytes, 扩展名)。"""
        last_err = "unknown error"
        for attempt in range(self.retries):
            try:
                raw, ctype = self._request(url, "https://mp.weixin.qq.com/", "image/avif,image/webp,image/apng,image/*,*/*;q=0.8")
                ok = ctype.lower().startswith("image/") and len(raw) >= 100
                if not ok:
                    # 少数 CDN 节点 Content-Type 是 application/octet-stream，再用魔数兜底
                    ok = len(raw) >= 100 and (
                        raw[:8] == b"\x89PNG\r\n\x1a\n"
                        or raw[:3] == b"\xff\xd8\xff"
                        or raw[:6] in (b"GIF87a", b"GIF89a")
                        or (raw[:4] == b"RIFF" and raw[8:12] == b"WEBP")
                        or b"<svg" in raw[:300].lower()
                    )
                if ok:
                    return raw, image_ext(ctype, raw, url)
                last_err = f"not an image (content-type={ctype!r}, {len(raw)} bytes)"
            except urllib.error.HTTPError as exc:
                last_err = f"HTTP {exc.code}"
                if exc.code not in (408, 429) and exc.code < 500:
                    break
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError, EOFError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
            if attempt + 1 < self.retries:
                self._sleep(attempt)
        raise FetchError(f"{last_err} ({url[:120]})")


def open_in_browser(url: str) -> bool:
    """用系统默认浏览器打开 URL，供用户手动通过微信验证。"""
    try:
        if sys.platform == "darwin":
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif os.name == "nt":  # Windows
            os.startfile(url)  # type: ignore[attr-defined]
        else:
            subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


def verify_with_human(
    url: str,
    client: HttpClient,
    wait: int = 300,
    poll: int = 15,
    allow_browser: bool = True,
    log=print,
) -> str | None:
    """遇到验证页时：在浏览器打开该文章页请人手动通过，之后轮询直到放行（或超时返回 None）。

    微信的验证多数按 IP 生效：人在浏览器里通过后，脚本这边的裸 HTTP 请求通常也会被放行。
    """
    log(f"  ⚠ 触发验证页 → 已用浏览器打开，请手动完成验证（最长等待 {wait}s）: {url}")
    if allow_browser:
        open_in_browser(url)
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(poll)
        try:
            page = client.get_text(url)
        except FetchError:
            continue
        if not detect_block_page(page):
            log("  ✓ 验证已通过，继续抓取")
            return page
    log(f"  ✗ {wait}s 内未通过验证")
    return None
