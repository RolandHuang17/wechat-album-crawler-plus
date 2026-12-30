"""文章页解析：按 DOM 结构输出 Markdown（保留标题/引用/列表/加粗/链接），图片与原位占位符。

与原项目的关键差别：
- 正确的 void 元素处理（br/img/hr… 不改变嵌套深度），正文在 #js_content 结束时干净收尾，
  不会把页面底部的「预览时标签不可点 / 不喜欢 / 微信扫一扫…」当成正文；
- 图片按出现顺序输出占位符 ``{{wx-img:N}}``，视频 iframe 输出 ``{{wx-cover:N}}``，
  由上层决定替换成本地路径、远程 URL 或丢弃；
- 提供 ``resolve_identity`` 从页面变量取 biz / mid / idx，用于把 /s/ 短链与长链去重成同一篇。
"""

from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser

VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}
HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
BLOCK_TAGS = {
    "p", "section", "div", "blockquote", "figure", "figcaption", "table", "thead", "tbody",
    "tfoot", "tr", "ul", "ol", "li", "pre", "header", "footer", "article", "aside", "dl", "dt", "dd",
}
SKIP_TAGS = {"script", "style", "svg", "noscript", "template"}

# 页面 UI 尾巴（兜底清理；正常在 void 修复后不需要）
UI_TAIL_MARKERS = ["预览时标签不可点", "微信扫一扫"]

IMG_TOKEN_RE = re.compile(r"\{\{wx-img:(\d+)\}\}")
COVER_TOKEN_RE = re.compile(r"\{\{wx-cover:(\d+)\}\}")


class ParseError(Exception):
    """页面里找不到文章正文（例如被删、仅图片/视频卡片、或被拦）。"""


@dataclass
class Article:
    title: str | None
    author: str | None
    account: str | None
    publish_time: str | None
    timestamp: int | None
    url: str | None
    body: str
    images: list[str] = field(default_factory=list)        # 去重后的图片 URL，按出现顺序
    video_covers: list[str] = field(default_factory=list)  # 视频封面 URL
    video_ids: list[str] = field(default_factory=list)     # mpvideo 的 vid

    @property
    def text_chars(self) -> int:
        """去掉图片/封面占位符后的正文字符数（不含空白）。"""
        plain = COVER_TOKEN_RE.sub("", IMG_TOKEN_RE.sub("", self.body))
        return len(re.sub(r"\s+", "", plain))


# --------------------------------------------------------------------------- 元信息


def _clean(value: str) -> str:
    value = re.sub(r"<[^>]+>", "", value)
    value = html.unescape(value)
    return re.sub(r"\s+", " ", value).strip()


def _first_match(patterns: list[str], source: str) -> str | None:
    for pattern in patterns:
        m = re.search(pattern, source, flags=re.I | re.S)
        if m:
            value = _clean(m.group(1))
            if value:
                return value
    return None


def _decode_js(value: str) -> str:
    value = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), value)
    value = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), value)
    for escaped, plain in (
        (r"\'", "'"), (r'\"', '"'), (r"\/", "/"), (r"\\", "\\"),
        (r"\n", "\n"), (r"\r", " "), (r"\t", " "),
    ):
        value = value.replace(escaped, plain)
    return html.unescape(value)


def _js_string(keys: list[str], source: str) -> str | None:
    for key in keys:
        k = re.escape(key)
        m = re.search(rf"\b{k}\s*:\s*'((?:\\.|[^'\\])*)'", source, flags=re.S)
        if m:
            v = re.sub(r"\s+", " ", _decode_js(m.group(1))).strip()
            if v:
                return v
        m = re.search(rf"window\.{k}(?:\s*=\s*window\.\w+)?\s*=\s*'((?:\\.|[^'\\])*)'", source, flags=re.S)
        if m:
            v = re.sub(r"\s+", " ", _decode_js(m.group(1))).strip()
            if v:
                return v
    return None


def extract_timestamp(source: str) -> int | None:
    m = re.search(r'var\s+ct\s*=\s*"(\d{10})"', source) or re.search(r"\bct\s*:\s*'(\d{10})'", source)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return None


def resolve_identity(source: str) -> dict[str, str]:
    """从页面脚本变量里取 biz / mid / idx（短链页面也能拿到）。"""
    out: dict[str, str] = {}
    for name in ("biz", "mid", "idx"):
        m = re.search(rf'\bvar\s+{name}\s*=\s*"([^"]+)"', source)
        if m and m.group(1):
            out[name] = m.group(1)
    return out


def same_account_links(source: str, biz: str) -> list[str]:
    """页面里指向同一公众号其他文章的链接（带 sn= 的才是有效链接）。"""
    if not biz:
        return []
    raw = re.findall(r"https?://mp\.weixin\.qq\.com/s\?__biz=" + re.escape(biz) + r"[^\"'<>\s]+", source)
    out, seen = [], set()
    for link in raw:
        link = html.unescape(link)
        if "sn=" not in link:
            continue  # scene=21 且无 sn= 的内链是死链
        if link not in seen:
            seen.add(link)
            out.append(link)
    return out


# --------------------------------------------------------------------------- 正文解析


def normalize_img_url(src: str) -> str:
    src = html.unescape((src or "").strip())
    if not src or src.startswith("data:"):
        return ""
    if src.startswith("//"):
        src = "https:" + src
    elif src.startswith("http://"):
        src = "https://" + src[7:]
    if not src.startswith("https://"):
        return ""
    return src


class _ContentParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_content = False
        self.depth = 0
        self.skip = 0
        self.parts: list[str] = []
        self.images: list[str] = []
        self._img_index: dict[str, int] = {}
        self.covers: list[str] = []
        self.video_ids: list[str] = []
        self._link_stack: list[str | None] = []

    # ---- helpers
    def _emit(self, text: str) -> None:
        self.parts.append(text)

    def _add_image(self, src: str) -> int | None:
        url = normalize_img_url(src)
        if not url:
            return None
        if url not in self._img_index:
            self._img_index[url] = len(self.images)
            self.images.append(url)
        return self._img_index[url]

    def _handle_img(self, attr: dict[str, str]) -> None:
        cls = (attr.get("class") or "").lower()
        if "emoji" in cls:  # 内联表情小图不算正文图片
            return
        idx = self._add_image(attr.get("data-src") or attr.get("src") or "")
        if idx is not None:
            self._emit(f"\n\n{{{{wx-img:{idx}}}}}\n\n")

    def _handle_iframe(self, attr: dict[str, str]) -> None:
        vid = attr.get("data-mpvid") or ""
        cover = attr.get("data-cover") or ""
        if vid and vid not in self.video_ids:
            self.video_ids.append(vid)
        if cover:
            import urllib.parse

            url = normalize_img_url(urllib.parse.unquote(cover))
            if url:
                self.covers.append(url)
                self._emit(f"\n\n{{{{wx-cover:{len(self.covers) - 1}}}}}\n\n")

    # ---- HTMLParser hooks
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k: (v or "") for k, v in attrs}
        if not self.in_content:
            if tag == "div" and attr.get("id") == "js_content":
                self.in_content = True
                self.depth = 1
            return
        if self.skip:  # 正在跳过 script/style/svg 内部
            if tag not in VOID_TAGS:
                self.skip += 1
            return
        if tag in SKIP_TAGS:
            self.skip = 1
            return
        if tag in VOID_TAGS:
            if tag == "br":
                self._emit("\n")
            elif tag == "img":
                self._handle_img(attr)
            elif tag == "hr":
                self._emit("\n\n---\n\n")
            return

        self.depth += 1
        if tag in HEADING_TAGS:
            self._emit("\n\n" + "#" * (HEADING_TAGS[tag] + 1) + " ")
        elif tag == "li":
            self._emit("\n- ")
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("*")
        elif tag in BLOCK_TAGS:
            self._emit("\n\n")
        elif tag == "a":
            href = (attr.get("href") or "").strip()
            if href.startswith("http"):
                self._link_stack.append(href)
                self._emit("[")
            else:
                self._link_stack.append(None)
        elif tag == "iframe":
            self._handle_iframe(attr)
        elif tag == "mpvoice":
            self._emit("\n\n（语音消息）\n\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self.in_content or self.skip:
            return
        if tag in SKIP_TAGS:
            return
        if tag == "img":
            self._handle_img({k: (v or "") for k, v in attrs})
        elif tag == "br":
            self._emit("\n")
        elif tag == "hr":
            self._emit("\n\n---\n\n")
        # 其余自闭合标签（如 <mp-style-type/>）不影响深度

    def handle_endtag(self, tag: str) -> None:
        if not self.in_content:
            return
        if self.skip:
            self.skip -= 1
            return
        if tag in VOID_TAGS:
            return
        if tag in HEADING_TAGS:
            self._emit("\n\n")
        elif tag in ("strong", "b"):
            self._emit("**")
        elif tag in ("em", "i"):
            self._emit("*")
        elif tag == "a":
            href = self._link_stack.pop() if self._link_stack else None
            if href:
                self._emit(f"]({href})")
        elif tag in BLOCK_TAGS:
            self._emit("\n\n")
        self.depth -= 1
        if self.depth <= 0:
            self.in_content = False

    def handle_data(self, data: str) -> None:
        if self.in_content and not self.skip:
            self._emit(data)

    # ---- 输出
    def text(self) -> str:
        raw = "".join(self.parts)
        for ch in ("\u200b", "\u200c", "\u200d", "\ufeff"):
            raw = raw.replace(ch, "")
        raw = raw.replace("\xa0", " ")
        for marker in UI_TAIL_MARKERS:
            i = raw.find(marker)
            if i != -1:
                raw = raw[:i]
        lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in raw.split("\n")]
        out = "\n".join(lines)
        out = re.sub(r"\n{3,}", "\n\n", out)
        return out.strip()


def parse_article(source: str, url: str | None = None) -> Article:
    """解析文章页 HTML。找不到正文抛 ParseError。"""
    title = _first_match(
        [
            r'id="activity-name"[^>]*>(.*?)</[^>]+>',
            r'<meta\s+property="og:title"\s+content="([^"]+)"',
            r'<meta\s+name="twitter:title"\s+content="([^"]+)"',
            r"<title>(.*?)</title>",
        ],
        source,
    ) or _js_string(["title", "msg_title"], source)
    if title:
        title = re.sub(r"\s*-\s*微信公众平台\s*$", "", title).strip() or None

    author = _first_match(
        [
            r'id="js_author_name"[^>]*>(.*?)</[^>]+>',
            r'class="[^"]*rich_media_meta_text[^"]*"[^>]*>(.*?)</',
        ],
        source,
    ) or _js_string(["author"], source)
    account = _first_match(
        [
            r'id="js_name"[^>]*>(.*?)</[^>]+>',
            r'nickname\s*=\s*"([^"]+)"',
            r'<meta\s+name="author"\s+content="([^"]+)"',
        ],
        source,
    ) or _js_string(["nick_name", "nickname"], source)

    timestamp = extract_timestamp(source)
    publish_time = (
        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))
        if timestamp
        else _first_match(
            [
                r'id="publish_time"[^>]*>(.*?)</[^>]+>',
                r'class="[^"]*rich_media_meta_text[^"]*"[^>]*>(\d{4}年\d{1,2}月\d{1,2}日.*?)</',
                r"\bcreate_time\s*:\s*'([^']+)'",
            ],
            source,
        )
    )

    parser = _ContentParser()
    parser.feed(source)
    parser.close()
    body = parser.text()
    if not body:
        raise ParseError("正文为空：未找到 div#js_content 或内容被页面脚本隐藏")

    return Article(
        title=title,
        author=author,
        account=account,
        publish_time=publish_time,
        timestamp=timestamp,
        url=url,
        body=body,
        images=parser.images,
        video_covers=parser.covers,
        video_ids=parser.video_ids,
    )
