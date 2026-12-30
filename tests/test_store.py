import json
import os
import tempfile
from pathlib import Path
import time
import unittest

from wxalbum import store
from wxalbum.parser import Article


class StoreTest(unittest.TestCase):
    def test_slug(self):
        self.assertEqual(store.slug("附总榜 | 中卫TOP10榜（12.30）"), "附总榜_中卫TOP10榜（12.30）")
        self.assertEqual(store.slug('a/b\\c:d*e?f"g<h>i|j k'), "a_b_c_d_e_f_g_h_i_j_k")
        self.assertEqual(store.slug("   "), "untitled")
        self.assertEqual(store.slug(None), "untitled")
        self.assertEqual(len(store.slug("字" * 100)), 60)
        self.assertEqual(store.slug("...tail... "), "tail")

    def test_day_of(self):
        ts = int(time.mktime((2026, 12, 30, 21, 0, 0, 0, 0, -1)))
        self.assertEqual(store.day_of(ts), "20261230")
        self.assertEqual(store.day_of(str(ts)), "20261230")
        self.assertEqual(store.day_of(None, "2026-08-29 18:25:28"), "20260829")
        self.assertEqual(store.day_of(None, None), "nodate")
        self.assertEqual(store.day_of("not-a-number", "bad"), "nodate")

    def test_md_target(self):
        self.assertEqual(store.md_target("../images/a/01.png"), "../images/a/01.png")
        self.assertEqual(store.md_target("../images/a (1)/01.png"), "<../images/a (1)/01.png>")

    def test_render_markdown(self):
        art = Article(
            title="标题一", author="小王", account="某公众号", publish_time="2026-12-30 21:01:03",
            timestamp=1, url="https://mp.weixin.qq.com/s/abc",
            body="开头\n\n{{wx-img:0}}\n\n中间 {{wx-img:1}}\n\n{{wx-cover:0}}\n\n结尾",
            images=["https://img/1.png", "https://img/2.png"], video_covers=["https://img/c.jpg"],
        )
        md = store.render_markdown(
            art,
            lambda i: f"![图{i + 1:02d}](../images/x/{i + 1:02d}.png)",
            lambda j: "![视频封面](../images/x/99.jpg)",
        )
        self.assertTrue(md.startswith("# 标题一\n\n公众号: 某公众号 / 作者: 小王 / 发布时间: 2026-12-30 21:01:03 / 原文: https://mp.weixin.qq.com/s/abc\n\n"))
        self.assertIn("开头\n\n![图01](../images/x/01.png)\n\n中间 ![图02](../images/x/02.png)", md)
        self.assertIn("![视频封面](../images/x/99.jpg)\n\n结尾", md)
        self.assertNotIn("{{wx-", md)
        self.assertNotIn("\n\n\n", md)

    def test_render_markdown_drops_images_when_empty(self):
        art = Article(title="t", author=None, account=None, publish_time=None, timestamp=None, url=None,
                      body="A\n\n{{wx-img:0}}\n\nB")
        md = store.render_markdown(art, lambda i: "", lambda j: "")
        self.assertTrue(md.endswith("A\n\nB\n"))
        self.assertNotIn("wx-img", md)

    def test_write_index(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "articles"))
            for name in ("a.md", "b.md", "c (1).md"):
                (Path(d) / "articles" / name).write_text("x", encoding="utf-8")
            ts1 = int(time.mktime((2026, 12, 30, 10, 0, 0, 0, 0, -1)))
            ts2 = int(time.mktime((2025, 8, 29, 10, 0, 0, 0, 0, -1)))
            entries = [
                {"title": "旧文章", "file": "articles/a.md", "create_time": ts2, "image_count": 1},
                {"title": "带|竖线", "file": "articles/b.md", "create_time": ts1, "image_count": 4},
                {"title": "带空格 (1)", "file": "articles/c (1).md", "create_time": str(ts1 + 86400), "image_count": 0},
                {"title": "未完成", "file": None, "create_time": ts1, "image_count": 0},
            ]
            path = store.write_index(d, entries)
            text = Path(path).read_text(encoding="utf-8")
            self.assertIn("共 3 篇", text)
            self.assertIn("带\\|竖线", text)          # 表格里的 | 被转义
            self.assertIn("<articles/c (1).md>", text)  # 含括号的路径被尖括号包住
            self.assertNotIn("未完成", text)
            # 按时间倒序：c → b → a
            self.assertLess(text.index("articles/b.md"), text.index("articles/a.md"))
            self.assertLess(text.index("articles/c (1).md"), text.index("articles/b.md"))

    def test_atomic_json(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "sub", "x.json")
            store.atomic_write_json(p, [{"a": "中文", "b": 1}])
            self.assertEqual(json.loads(Path(p).read_text(encoding="utf-8")), [{"a": "中文", "b": 1}])
            self.assertFalse(os.path.exists(p + ".tmp"))


if __name__ == "__main__":
    unittest.main()
