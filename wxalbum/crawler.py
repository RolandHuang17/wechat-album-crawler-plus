"""抓取编排：合集翻页、去重登记、断点续跑、增量更新、限流/验证应对、图片本地化。

命令行的主要入口是 ``Archiver``：

    arch = Archiver(out_dir, client, images="download", ...)
    arch.load()                      # 读已有 articles.json，识别已完成条目
    arch.seed(url=..., biz=..., albums=[...])   # 发现 biz / 合集 / 入队
    arch.run()                       # 顺序抓取，逐篇落盘，最后写索引与汇总
"""

from __future__ import annotations

import html
import json
import os
import random
import re
import time
import urllib.parse
from collections import deque

from .http import FetchError, HttpClient, detect_block_page, verify_with_human
from .parser import ParseError, parse_article, resolve_identity, same_account_links
from . import store

ALBUM_API = "https://mp.weixin.qq.com/mp/appmsgalbum"
PAGE_SIZE = 20


def norm_link(link: str) -> tuple[str, str]:
    """规范化链接并返回去重 key。

    key 规则：长链 → ``mid:idx``；短链 /s/<id> → ``s:<id>``（抓到页面后再升级为 mid:idx）；
    其他 → 链接本身。
    """
    link = (link or "").strip()
    while html.unescape(link) != link:
        link = html.unescape(link)
    link = link.replace("\\x26", "&").split("#")[0]
    if link.startswith("http://"):
        link = "https://" + link[7:]
    m = re.search(r"[?&]mid=(\d+).*?[?&]idx=(\d+)", link)
    if m:
        return link, f"{m.group(1)}:{m.group(2)}"
    m = re.search(r"/s/([A-Za-z0-9_-]+)", link)
    if m:
        return link, f"s:{m.group(1)}"
    return link, link


def album_articles(client: HttpClient, biz: str, album_id: str, log=print) -> tuple[str | None, list[dict]]:
    """翻完一个合集，返回 (合集标题, 条目列表)。分页请求失败会重试。"""
    params = {"action": "getalbum", "__biz": biz, "album_id": album_id, "count": PAGE_SIZE, "f": "json"}
    title: str | None = None
    items: list[dict] = []
    while True:
        url = f"{ALBUM_API}?{urllib.parse.urlencode(params)}"
        data = None
        last_err: object = "unknown"
        for attempt in range(3):
            try:
                data = json.loads(client.get_text(url))
                if not isinstance(data, dict):
                    raise ValueError("unexpected JSON")
                break
            except (FetchError, ValueError) as exc:
                last_err = exc
                data = None
                if attempt < 2:
                    time.sleep(3 * (attempt + 1))
        if data is None:
            raise FetchError(f"album {album_id} list failed: {last_err}")
        resp = data.get("getalbum_resp") or {}
        title = title or (resp.get("base_info") or {}).get("title")
        page = resp.get("article_list") or []
        if isinstance(page, dict):
            page = [page]
        items += page
        if str(resp.get("continue_flag")) != "1" or not page:
            return title, items
        params.update(begin_msgid=page[-1]["msgid"], begin_itemidx=page[-1]["itemidx"])
        time.sleep(random.uniform(0.8, 1.4))


class Archiver:
    def __init__(
        self,
        out_dir: str,
        client: HttpClient,
        *,
        images: str = "download",
        follow: bool = False,
        update: bool = False,
        since: str | None = None,
        until: str | None = None,
        limit: int = 0,
        delay: tuple[float, float] = (2.0, 4.0),
        assist: bool = True,
        verify_wait: int = 300,
        block_wait: int = 600,
        max_blocks: int = 3,
        log=print,
    ) -> None:
        self.out = out_dir
        self.client = client
        self.images = images          # download | remote | none
        self.follow = follow
        self.update = update
        self.since = since
        self.until = until
        self.limit = limit or 0
        self.delay = delay
        self.assist = assist
        self.verify_wait = verify_wait
        self.block_wait = block_wait
        self.max_blocks = max_blocks
        self.log = log

        self.entries: list[dict] = []
        self.by_key: dict[str, dict] = {}
        self.by_link: dict[str, dict] = {}
        self.completed: set[str] = set()
        self.queue: deque[str] = deque()
        self.queued: set[str] = set()
        self.processed: set[str] = set()
        self.albums: dict[str, dict] = {}
        self.known_albums: set[str] = set()
        self.biz = ""
        self.attempted = 0
        self.fetched = 0
        self.failed: list[tuple[str, str, str]] = []

    # ------------------------------------------------------------------ 状态
    def is_complete(self, e: dict) -> bool:
        f = e.get("file")
        if not f or not os.path.exists(os.path.join(self.out, f)):
            return False
        if self.images == "download":
            imgs = e.get("images")
            if imgs is None:
                return False
            return all(os.path.exists(os.path.join(self.out, p)) for p in imgs)
        return True

    def load(self) -> None:
        """载入已有 articles.json 作为续跑清单。"""
        list_path = os.path.join(self.out, "articles.json")
        if os.path.exists(list_path):
            try:
                with open(list_path, encoding="utf-8") as f:
                    data = json.load(f)
            except (ValueError, OSError):
                data = []
            if not isinstance(data, list):
                data = []
            for raw in data:
                if not isinstance(raw, dict) or not raw.get("link"):
                    continue
                canon, k = norm_link(raw["link"])
                raw["link"] = canon
                raw.setdefault("key", k)
                raw.setdefault("album", [])
                raw.setdefault("images", [])
                raw.setdefault("image_count", len(raw.get("images") or []))
                self.entries.append(raw)
                self.by_key.setdefault(raw["key"], raw)
                self.by_link.setdefault(canon, raw)
                if self.is_complete(raw):
                    self.completed.add(raw["key"])
            if self.entries:
                self.log(f"续跑：已有 {len(self.completed)}/{len(self.entries)} 篇完成，自动跳过")
        os.makedirs(os.path.join(self.out, "articles"), exist_ok=True)
        os.makedirs(os.path.join(self.out, "images"), exist_ok=True)

    def _in_window(self, e: dict) -> bool:
        ct = e.get("create_time")
        if not ct:
            return True
        try:
            day = time.strftime("%Y-%m-%d", time.localtime(int(ct)))
        except (TypeError, ValueError, OSError):
            return True
        if self.since and day < self.since:
            return False
        if self.until and day > self.until:
            return False
        return True

    # ------------------------------------------------------------------ 登记 / 入队
    def register(self, url: str, title=None, create_time=None, album=None, key=None) -> dict:
        canon, k = norm_link(url)
        key = key or k
        e = self.by_key.get(key) or self.by_link.get(canon)
        if e is None:
            e = {
                "key": key, "title": title, "link": canon, "create_time": None,
                "publish_time": None, "album": [], "file": None, "images": [], "image_count": 0,
            }
            self.entries.append(e)
            self.by_key[key] = e
            self.by_link[canon] = e
        if title and not e.get("title"):
            e["title"] = title
        if create_time not in (None, "") and not e.get("create_time"):
            try:
                e["create_time"] = int(create_time)
            except (TypeError, ValueError):
                pass
        if album and album not in e.get("album", []):
            e.setdefault("album", []).append(album)
        return e

    def enqueue(self, e: dict | None) -> None:
        if e is None:
            return
        k = e["key"]
        if k in self.queued or k in self.processed or k in self.completed:
            return
        if not self._in_window(e):
            return
        self.queued.add(k)
        self.queue.append(k)

    # ------------------------------------------------------------------ 发现
    def _pass_block(self, url: str) -> str | None:
        if not self.assist:
            return None
        return verify_with_human(
            url, self.client, wait=self.verify_wait, poll=15, allow_browser=True, log=self.log
        )

    def seed(self, url: str | None = None, biz: str | None = None, albums: list[str] | None = None) -> None:
        """抓种子页 → 拿 biz 与合集 ID → 登记种子文章 → 拉合集列表入队。"""
        seed_page = ""
        seed_key = None
        if url:
            canon, _ = norm_link(url)
            try:
                seed_page = self.client.get_text(canon)
            except FetchError as err:
                self.log(f"种子页抓取失败：{err}")
            if seed_page and detect_block_page(seed_page):
                self.log(f"种子页被拦截（{detect_block_page(seed_page)}）")
                seed_page = self._pass_block(canon) or ""
            if seed_page:
                ident = resolve_identity(seed_page)
                if ident.get("biz"):
                    biz = ident["biz"]
                elif not biz:
                    m = re.search(r'biz\s*[:=]\s*"([A-Za-z0-9+/=]{8,})"', seed_page) or re.search(
                        r"__biz=([A-Za-z0-9+/=%]{8,})", canon
                    )
                    if m:
                        biz = urllib.parse.unquote(html.unescape(m.group(1)))
                if ident.get("mid") and ident.get("idx"):
                    seed_key = f"{ident['mid']}:{ident['idx']}"
            e = self.register(canon, key=seed_key) if seed_key else self.register(canon)
            if seed_key and e["key"] != seed_key and seed_key not in self.by_key:
                self.by_key.pop(e["key"], None)
                e["key"] = seed_key
                self.by_key[seed_key] = e
        if not biz:
            raise SystemExit("无法确定公众号 __biz（种子页可能被拦截）→ 请加 --biz \"...\" 重试")
        self.biz = biz

        album_ids: list[str] = list(albums or [])
        if not album_ids and seed_page:
            album_ids = sorted(set(re.findall(r"album_id=(\d+)", seed_page)))
        if not album_ids and not url:
            raise SystemExit("没有可抓的内容：请提供文章 URL，或同时给出 --biz 和 --album")

        if url:
            self.enqueue(self.by_link.get(norm_link(url)[0]))
        for aid in album_ids:
            self.add_album(aid)
        if not album_ids and seed_page:
            self.log("提示：种子页里没有合集 ID，本次只抓这一篇（可用 --album 指定合集）")

    def _page_all_done(self, page: list[dict]) -> bool:
        for x in page:
            _, k = norm_link(x["url"])
            e = self.by_key.get(k)
            if e is None or e["key"] not in self.completed:
                return False
        return True

    def add_album(self, aid: str) -> None:
        if aid in self.known_albums:
            return
        self.known_albums.add(aid)
        try:
            title, items = album_articles(self.client, self.biz, aid, log=self.log)
        except FetchError as err:
            self.log(f"合集 {aid} 列表抓取失败：{err}")
            self.known_albums.discard(aid)
            return
        self.albums[aid] = {"title": title, "count": len(items)}
        self.log(f"合集 {aid} 《{title}》 共 {len(items)} 篇")
        pages = [items[i:i + PAGE_SIZE] for i in range(0, len(items), PAGE_SIZE)]
        chosen: list[dict] = []
        for pg in pages:
            if self.update and self._page_all_done(pg):
                break  # 增量模式：从新到旧，整页都是已完成的就停
            chosen += pg
        for x in chosen:
            if not self._in_window({"create_time": x.get("create_time")}):
                continue  # --since/--until 之外的文章不登记、不入队
            e = self.register(x["url"], title=x.get("title"), create_time=x.get("create_time"), album=title)
            self.enqueue(e)

    # ------------------------------------------------------------------ 抓取
    def _unique_md(self, stem: str, e: dict) -> str:
        def taken(rel: str) -> bool:
            return any(x is not e and x.get("file") == rel for x in self.entries)

        rel = f"articles/{stem}.md"
        if not taken(rel):
            return rel
        n = 2
        while taken(f"articles/{stem}_{n}.md"):
            n += 1
        return f"articles/{stem}_{n}.md"

    def process_entry(self, e: dict) -> bool:
        url = e["link"]
        page = None
        blocks = 0
        while True:
            try:
                page = self.client.get_text(url)
            except FetchError as err:
                self.failed.append((e.get("title") or url, url, str(err)[:140]))
                self.log(f"  ✗ 抓取失败：{err}")
                return False
            reason = detect_block_page(page)
            if not reason:
                break
            blocks += 1
            if blocks > self.max_blocks:
                self.failed.append((e.get("title") or url, url, f"blocked x{self.max_blocks}"))
                self.log(f"  ✗ 连续 {self.max_blocks} 次被拦截，跳过本篇")
                return False
            got = self._pass_block(url)
            if got:
                page = got
                break
            self.log(f"  ⏳ 验证未通过（{reason}），等待 {self.block_wait}s 后重试…")
            time.sleep(self.block_wait)

        try:
            art = parse_article(page, url)
        except ParseError as err:
            self.failed.append((e.get("title") or url, url, f"无正文：{err}"))
            self.log(f"  ✗ 无正文：{err}")
            return False

        # 用页面变量校准 canonical key（mid:idx），短链/长链同一篇只记一次
        ident = resolve_identity(page)
        if ident.get("mid") and ident.get("idx"):
            ckey = f"{ident['mid']}:{ident['idx']}"
            if ckey != e["key"]:
                if ckey in self.by_key and self.by_key[ckey] is not e:
                    other = self.by_key[ckey]
                    self.entries = [x for x in self.entries if x is not e]
                    self.by_key.pop(e["key"], None)
                    self.processed.add(ckey)
                    e = other
                elif ckey not in self.by_key:
                    old = e["key"]
                    self.by_key.pop(old, None)
                    e["key"] = ckey
                    self.by_key[ckey] = e
                    self.processed.add(ckey)

        title = art.title or e.get("title") or "untitled"
        if art.title:
            e["title"] = art.title
        e["publish_time"] = art.publish_time
        if not e.get("create_time") and art.timestamp:
            e["create_time"] = art.timestamp
        if art.account:
            e["account"] = art.account
        e["text_chars"] = art.text_chars
        e["video_ids"] = art.video_ids

        day = store.day_of(e.get("create_time"), art.publish_time)
        md_rel = self._unique_md(f"{day}_{store.slug(title)}", e)
        stem = os.path.splitext(os.path.basename(md_rel))[0]
        md_abs = os.path.join(self.out, md_rel)
        md_dir = os.path.dirname(md_abs)

        saved: dict[int, str] = {}
        cover_saved: dict[int, str] = {}
        img_rels: list[str] = []
        if self.images == "download":
            img_dir = os.path.join(self.out, "images", stem)

            def grab(u: str, fn: str) -> str | None:
                try:
                    data, ext = self.client.get_image(u)
                except FetchError as err:
                    self.log(f"  ⚠ 图片下载失败：{err}")
                    return None
                os.makedirs(img_dir, exist_ok=True)
                with open(os.path.join(img_dir, f"{fn}.{ext}"), "wb") as f:
                    f.write(data)
                time.sleep(0.08)
                return f"images/{stem}/{fn}.{ext}"

            for i, u in enumerate(art.images):
                rel = grab(u, f"{i + 1:02d}")
                if rel:
                    saved[i] = rel
                    img_rels.append(rel)
            base = len(art.images)
            for j, u in enumerate(art.video_covers):
                rel = grab(u, f"{base + j + 1:02d}")
                if rel:
                    cover_saved[j] = rel
                    img_rels.append(rel)

        def md_link(rel_out: str) -> str:
            return store.md_target(os.path.relpath(os.path.join(self.out, rel_out), md_dir).replace(os.sep, "/"))

        def image_md(i: int) -> str:
            if self.images == "remote":
                return f"![图{i + 1:02d}]({art.images[i]})"
            if self.images == "none":
                return ""
            rel = saved.get(i)
            if not rel:
                return f"![图片下载失败]({art.images[i]})"
            return f"![图{i + 1:02d}]({md_link(rel)})"

        def cover_md(j: int) -> str:
            if self.images == "remote":
                return f"![视频封面]({art.video_covers[j]})"
            if self.images == "none":
                return ""
            rel = cover_saved.get(j)
            if not rel:
                return f"![视频封面]({art.video_covers[j]})"
            return f"![视频封面]({md_link(rel)})"

        store.atomic_write_text(md_abs, store.render_markdown(art, image_md, cover_md))

        e["file"] = md_rel
        e["images"] = img_rels
        e["image_count"] = len(img_rels)
        e["video_cover"] = bool(art.video_covers)
        e["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        self.completed.add(e["key"])
        self.by_key.setdefault(e["key"], e)
        self.by_link.setdefault(e["link"], e)

        if self.follow:  # 继续发现更多合集 / 同号文章
            for aid in sorted(set(re.findall(r"album_id=(\d+)", page)) - self.known_albums):
                self.add_album(aid)
            for raw in same_account_links(page, ident.get("biz") or self.biz):
                canon, _ = norm_link(raw)
                if canon not in self.by_link:
                    self.enqueue(self.register(canon))
        return True

    # ------------------------------------------------------------------ 主循环
    def run(self) -> None:
        while self.queue:
            if self.limit and self.attempted >= self.limit:
                self.log(f"已达到 --limit {self.limit}，队列剩余 {len(self.queue)} 篇，下次运行自动续跑")
                break
            key = self.queue.popleft()
            self.queued.discard(key)
            e = self.by_key.get(key)
            if e is None or key in self.processed or key in self.completed:
                continue
            if not self._in_window(e):
                continue
            self.attempted += 1
            t0 = time.time()
            ok = self.process_entry(e)
            if ok:
                self.fetched += 1
            self.save_manifest()
            name = (e.get("title") or e["link"])[:36]
            self.log(
                f"[{self.attempted}] {'OK' if ok else 'FAIL'} {name} | 图 {e.get('image_count', 0)} | "
                f"{time.time() - t0:.1f}s | 队列 {len(self.queue)}"
            )
            if self.queue and not (self.limit and self.attempted >= self.limit):
                time.sleep(random.uniform(*self.delay))
        self.finish()

    def save_manifest(self) -> None:
        store.atomic_write_json(os.path.join(self.out, "articles.json"), self.entries)

    def finish(self) -> None:
        self.save_manifest()
        store.atomic_write_json(os.path.join(self.out, "albums.json"), self.albums)
        store.write_index(self.out, self.entries)
        done = sum(1 for e in self.entries if e["key"] in self.completed)
        left = [e for e in self.entries if e["key"] not in self.completed]
        imgs = sum(e.get("image_count", 0) for e in self.entries if e["key"] in self.completed)
        self.log("─" * 56)
        self.log(f"完成 {done}/{len(self.entries)} 篇 · 图片 {imgs} 张 · 未完成 {len(left)} 篇 · 本次抓取 {self.fetched} 篇 · 失败 {len(self.failed)} 篇")
        for t, _u, why in self.failed[:10]:
            self.log(f"  失败：{t} | {why}")
        self.log(f"输出目录：{os.path.abspath(self.out)}")
        if left:
            self.log("提示：未完成的文章再次运行同一命令即可续跑（已完成的自动跳过）。")
