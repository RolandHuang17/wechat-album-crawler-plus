import contextlib
import io
import json
import os
import tempfile
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from wxalbum.crawler import ALBUM_API, PAGE_SIZE, Archiver, album_articles, norm_link
from wxalbum.http import FetchError

BIZ = "MzA1NTU1NTU1NQ=="
SEED_URL = "https://mp.weixin.qq.com/s/SHORTseed1"
IMG = "https://mmbiz.qpic.cn/img/1.png"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 200


def ts(y, mo, d, h=21):
    return int(time.mktime((y, mo, d, h, 0, 0, 0, 0, -1)))


def long_link(mid, idx=1):
    return f"https://mp.weixin.qq.com/s?__biz={BIZ}&mid={mid}&idx={idx}&sn=sn{mid}"


def article_html(title, mid, idx="1", ct="0", body="<p>正文</p>", album_id=None):
    album = (
        f'<p><a href="https://mp.weixin.qq.com/mp/appmsgalbum?action=getalbum&amp;__biz={BIZ}&amp;album_id={album_id}">合集</a></p>'
        if album_id else ""
    )
    return (
        f'<html><head><title>{title}</title></head><body>'
        f'<h1 id="activity-name">{title}</h1><div id="js_author_name">作者</div><a id="js_name">某公众号</a>'
        f'<script>var ct = "{ct}"; var biz = "{BIZ}" || ""; var mid = "{mid}" || ""; var idx = "{idx}" || "";</script>'
        f'<div id="js_content">{body}{album}</div><div>预览时标签不可点 不喜欢</div></body></html>'
    )


def item(mid, title, ct, idx=1, msgid=None):
    return {
        "title": title,
        "create_time": str(ct),
        "url": f"http://mp.weixin.qq.com/s?__biz={BIZ}&mid={mid}&idx={idx}&sn=sn{mid}",
        "msgid": str(msgid or mid),
        "itemidx": str(idx),
    }


class FakeClient:
    """最小化的 HttpClient 替身：按 URL 返回预置内容。"""

    def __init__(self):
        self.albums = {}   # aid -> {"title", "pages": [[item,...], ...]}
        self.pages = {}    # url -> html
        self.images = {}   # url -> (bytes, ext)
        self.calls = []

    def add_album(self, aid, title, pages):
        self.albums[aid] = {"title": title, "pages": pages}

    def get_text(self, url):
        self.calls.append(url)
        if url.startswith(ALBUM_API):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            a = self.albums[q["album_id"][0]]
            pages = a["pages"]
            idx = 0
            if "begin_msgid" in q:
                for i, pg in enumerate(pages):
                    if str(pg[-1]["msgid"]) == q["begin_msgid"][0]:
                        idx = i + 1
                        break
            cont = idx < len(pages) - 1
            payload = {
                "getalbum_resp": {
                    "base_info": {"title": a["title"]},
                    "continue_flag": "1" if cont else "0",
                    "article_list": pages[idx],
                }
            }
            return json.dumps(payload, ensure_ascii=False)
        if url in self.pages:
            return self.pages[url]
        raise FetchError("404 " + url)

    def get_image(self, url):
        self.calls.append(url)
        if url in self.images:
            return self.images[url]
        raise FetchError("no image " + url)


def silent(*_a, **_k):
    pass


class NormLinkTest(unittest.TestCase):
    def test_long_link_key(self):
        link = "http://mp.weixin.qq.com/s?__biz=MzA==&amp;mid=2247&amp;idx=1&amp;sn=abc#rd"
        canon, key = norm_link(link)
        self.assertEqual(key, "2247:1")
        self.assertTrue(canon.startswith("https://mp.weixin.qq.com/s?"))
        self.assertIn("&mid=2247", canon)
        self.assertNotIn("#rd", canon)
        self.assertNotIn("amp;", canon)

    def test_short_link_key(self):
        canon, key = norm_link("https://mp.weixin.qq.com/s/KOrpVyZ02dHsZjBgqw_KFg")
        self.assertEqual(key, "s:KOrpVyZ02dHsZjBgqw_KFg")

    def test_other_link(self):
        canon, key = norm_link("https://example.com/a")
        self.assertEqual(key, canon)


class AlbumListTest(unittest.TestCase):
    @mock.patch("wxalbum.crawler.time.sleep", lambda *_: None)
    def test_pagination(self):
        c = FakeClient()
        c.add_album("777", "T0前十榜", [
            [item(3, "第三新", 300), item(2, "第二", 200)],
            [item(1, "最旧", 100)],
        ])
        title, items = album_articles(c, BIZ, "777")
        self.assertEqual(title, "T0前十榜")
        self.assertEqual([x["mid"] if "mid" in x else x["msgid"] for x in items], ["3", "2", "1"])
        # 第二次请求必须带 begin_msgid / begin_itemidx
        self.assertEqual(len(c.calls), 2)
        self.assertIn("begin_msgid=2", c.calls[1])
        self.assertIn("begin_itemidx=1", c.calls[1])

    @mock.patch("wxalbum.crawler.time.sleep", lambda *_: None)
    def test_failure_raises(self):
        class Dead(FakeClient):
            def get_text(self, url):
                raise FetchError("boom")
        with self.assertRaises(FetchError):
            album_articles(Dead(), BIZ, "777")


class ArchiverTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = self.tmp.name
        self.t_new = ts(2026, 12, 30)
        self.t_old = ts(2026, 12, 29)
        self.patcher = mock.patch("wxalbum.crawler.time.sleep", lambda *_: None)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def build_client(self, with_new=True):
        c = FakeClient()
        pages = [[
            item(1001, "新文章 12.30", self.t_new),
            item(1000, "旧文章 12.29", self.t_old),
        ]]
        c.add_album("777", "T0前十榜", pages)
        c.pages[SEED_URL] = article_html(
            "新文章 12.30", 1001, ct=str(self.t_new),
            body=f'<p>开头</p><p><img data-src="{IMG}"></p><p>结尾</p>', album_id="777",
        )
        c.pages[long_link(1000)] = article_html("旧文章 12.29", 1000, ct=str(self.t_old), body="<p>只有文字</p>")
        c.images[IMG] = (PNG, "png")
        return c

    def make_arch(self, client, **kw):
        kw.setdefault("images", "download")
        kw.setdefault("delay", (0, 0))
        return Archiver(self.out, client, log=silent, **kw)

    def load_manifest(self):
        return json.loads((Path(self.out) / "articles.json").read_text(encoding="utf-8"))

    def test_full_run_seed_dedupe_and_images(self):
        c = self.build_client()
        arch = self.make_arch(c)
        arch.load()
        arch.seed(url=SEED_URL)
        arch.run()

        arts = self.load_manifest()
        self.assertEqual(len(arts), 2, "种子短链与合集第一篇应合并为一条")
        by_key = {a["key"]: a for a in arts}
        self.assertEqual(set(by_key), {"1001:1", "1000:1"})

        seed = by_key["1001:1"]
        self.assertEqual(seed["link"], SEED_URL)                 # 原文保留用户给的短链
        self.assertEqual(seed["album"], ["T0前十榜"])
        self.assertEqual(seed["create_time"], self.t_new)
        self.assertEqual(seed["image_count"], 1)
        self.assertEqual(seed["images"], ["images/20261230_新文章_12.30/01.png"])
        self.assertEqual(seed["title"], "新文章 12.30")

        md = (Path(self.out) / seed["file"]).read_text(encoding="utf-8")
        self.assertTrue(md.startswith("# 新文章 12.30\n\n"))
        self.assertIn("公众号: 某公众号 / 作者: 作者 / 发布时间:", md)
        self.assertIn(f"原文: {SEED_URL}", md)
        self.assertIn("![图01](../images/20261230_新文章_12.30/01.png)", md)
        self.assertLess(md.index("开头"), md.index("![图01]"))
        self.assertLess(md.index("![图01]"), md.index("结尾"))
        self.assertNotIn("预览时标签不可点", md)
        self.assertTrue(os.path.exists(os.path.join(self.out, seed["images"][0])))

        old = by_key["1000:1"]
        self.assertEqual(old["image_count"], 0)
        self.assertTrue(os.path.exists(os.path.join(self.out, old["file"])))

        albums = json.loads((Path(self.out) / "albums.json").read_text(encoding="utf-8"))
        self.assertEqual(albums, {"777": {"title": "T0前十榜", "count": 2}})
        index = (Path(self.out) / "index.md").read_text(encoding="utf-8")
        self.assertIn("新文章 12.30", index)
        self.assertIn("旧文章 12.29", index)
        self.assertLess(index.index("新文章 12.30"), index.index("旧文章 12.29"))

    def test_resume_skips_completed(self):
        c = self.build_client()
        arch = self.make_arch(c)
        arch.load()
        arch.seed(url=SEED_URL)
        arch.run()
        self.assertEqual(arch.fetched, 2)

        c2 = self.build_client()
        arch2 = self.make_arch(c2)
        arch2.load()
        arch2.seed(url=SEED_URL)
        arch2.run()
        self.assertEqual(arch2.fetched, 0, "已完成的文章不应重复抓取")
        self.assertFalse(any(long_link(1000) in u for u in c2.calls))

    def test_update_only_fetches_new(self):
        c = self.build_client()
        arch = self.make_arch(c)
        arch.load()
        arch.seed(url=SEED_URL)
        arch.run()

        t_newest = ts(2026, 12, 31)
        c.albums["777"]["pages"][0].insert(0, item(1002, "更新文章 12.31", t_newest))
        c.pages[long_link(1002)] = article_html("更新文章 12.31", 1002, ct=str(t_newest), body="<p>新内容</p>")

        arch2 = self.make_arch(c, update=True)
        arch2.load()
        arch2.seed(url=SEED_URL)
        arch2.run()
        self.assertEqual(arch2.fetched, 1)
        self.assertEqual(len(self.load_manifest()), 3)
        self.assertEqual(arch2.attempted, 1)

    def test_since_filters_before_register(self):
        c = self.build_client()
        arch = self.make_arch(c, since="2026-12-30")
        arch.load()
        arch.seed(url=SEED_URL)
        arch.run()
        arts = self.load_manifest()
        self.assertEqual([a["key"] for a in arts], ["1001:1"])
        self.assertEqual(arch.fetched, 1)

    def test_remote_images_mode(self):
        c = self.build_client()
        arch = self.make_arch(c, images="remote")
        arch.load()
        arch.seed(url=SEED_URL)
        arch.run()
        seed = self.load_manifest()[0]
        md = (Path(self.out) / seed["file"]).read_text(encoding="utf-8")
        self.assertIn(f"![图01]({IMG})", md)
        self.assertEqual(seed["images"], [])
        self.assertFalse(os.path.exists(os.path.join(self.out, "images", "20261230_新文章_12.30")))

    def test_failed_article_kept_pending_for_resume(self):
        c = self.build_client()
        c.pages[long_link(1000)] = "<html><body>文章被删除</body></html>"  # 无 js_content
        arch = self.make_arch(c)
        arch.load()
        arch.seed(url=SEED_URL)
        arch.run()
        arts = self.load_manifest()
        pending = [a for a in arts if not a.get("file")]
        self.assertEqual([a["key"] for a in pending], ["1000:1"])
        self.assertEqual(len(arch.failed), 1)


class CliTest(unittest.TestCase):
    def test_requires_url_or_biz_album(self):
        from wxalbum.cli import main
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            main([])
        self.assertEqual(cm.exception.code, 2)

    def test_bad_date_rejected(self):
        from wxalbum.cli import main
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            main(["https://mp.weixin.qq.com/s/x", "--since", "2026/01/01"])
        self.assertEqual(cm.exception.code, 2)

    def test_main_returns_zero_on_empty_album_run(self):
        import wxalbum.cli as cli_mod
        from wxalbum.cli import main

        c = FakeClient()
        c.add_album("777", "空合集", [[]])
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(cli_mod, "HttpClient", lambda **kw: c), \
                mock.patch("wxalbum.crawler.time.sleep", lambda *_: None):
            with contextlib.redirect_stdout(io.StringIO()):
                code = main(["--biz", BIZ, "--album", "777", "-o", d, "--images", "none"])
        self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
