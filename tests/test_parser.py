import time
import unittest

from wxalbum.parser import (
    Article,
    ParseError,
    normalize_img_url,
    parse_article,
    resolve_identity,
    same_account_links,
)

BIZ = "MzA1NTU1NTU1NQ=="


def make_page(body: str = "", title: str = "测试文章 标题", ct: str = "1760000000",
              mid: str = "123456", idx: str = "1", tail: str = "预览时标签不可点 不喜欢 微信扫一扫 关注该公众号") -> str:
    return f"""<!DOCTYPE html><html><head><title>{title} - 微信公众平台</title></head><body>
<h1 id="activity-name"> {title} </h1>
<div id="js_author_name"> 作者甲 </div>
<a id="js_name"> 某公众号 </a>
<script>var ct = "{ct}"; var biz = "{BIZ}" || ""; var mid = "{mid}" || ""; var idx = "{idx}" || "";</script>
<div class="rich_media_content" id="js_content">{body}</div>
<div id="js_article_bottom_bar">{tail}</div>
</body></html>"""


class ParserTest(unittest.TestCase):
    def test_structure_and_no_page_junk(self):
        body = (
            "<section><p>第一段<br>换行<br/>再换行 <strong>重点</strong> 和 "
            '<a href="https://example.com/x">链接</a></p></section>'
            "<h2>小标题</h2>"
            '<p><img data-src="https://mmbiz.qpic.cn/a/640?wx_fmt=png&amp;from=appmsg" /></p>'
            "<blockquote><p>引用的话</p></blockquote>"
            "<ul><li>条目一</li><li>条目二</li></ul>"
        )
        art = parse_article(make_page(body), "https://mp.weixin.qq.com/s/xxxx")
        self.assertEqual(art.title, "测试文章 标题")
        self.assertEqual(art.account, "某公众号")
        self.assertEqual(art.author, "作者甲")
        self.assertEqual(art.timestamp, 1760000000)
        self.assertEqual(art.publish_time, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(1760000000)))
        # 正文结构
        self.assertIn("第一段\n换行\n再换行 **重点** 和 [链接](https://example.com/x)", art.body)
        self.assertIn("### 小标题", art.body)
        self.assertIn("引用的话", art.body)
        self.assertIn("- 条目一", art.body)
        self.assertIn("{{wx-img:0}}", art.body)
        # 关键：void 元素（br/img）不破坏深度计数，正文结束后不再吞页面 UI
        for junk in ("预览时标签不可点", "不喜欢", "微信扫一扫", "关注该公众号"):
            self.assertNotIn(junk, art.body)
        self.assertEqual(art.images, ["https://mmbiz.qpic.cn/a/640?wx_fmt=png&from=appmsg"])

    def test_images_dedup_normalize_and_skip_emoji(self):
        body = (
            '<p><img src="data:image/svg+xml,placeholder" data-src="//mmbiz.qpic.cn/b/640"></p>'
            '<p><img data-src="https://mmbiz.qpic.cn/b/640"></p>'
            '<p><img class="we-emoji" data-src="https://mmbiz.qpic.cn/emoji/1.png"></p>'
            '<p><img data-src="http://mmbiz.qpic.cn/c/640?wx_fmt=jpeg"></p>'
            '<p><img src="https://mmbiz.qpic.cn/d/640"></p>'
        )
        art = parse_article(make_page(body))
        self.assertEqual(
            art.images,
            ["https://mmbiz.qpic.cn/b/640", "https://mmbiz.qpic.cn/c/640?wx_fmt=jpeg", "https://mmbiz.qpic.cn/d/640"],
        )
        # 同一张图出现两次 → 两个占位符指向同一个索引
        self.assertEqual(art.body.count("{{wx-img:0}}"), 2)
        self.assertNotIn("emoji", " ".join(art.images))

    def test_video_iframe_cover_and_vid(self):
        body = (
            "<p>看视频——</p>"
            '<iframe class="video_iframe" data-mpvid="wxv_123" '
            'data-cover="http%3A%2F%2Fmmbiz.qpic.cn%2Fcover%2F0%3Fwx_fmt%3Djpeg"></iframe>'
        )
        art = parse_article(make_page(body))
        self.assertEqual(art.video_ids, ["wxv_123"])
        self.assertEqual(art.video_covers, ["https://mmbiz.qpic.cn/cover/0?wx_fmt=jpeg"])
        self.assertIn("{{wx-cover:0}}", art.body)

    def test_text_only_page_raises(self):
        with self.assertRaises(ParseError):
            parse_article("<html><body><p>没有正文容器</p></body></html>")

    def test_identity_and_timestamp(self):
        html = make_page("<p>x</p>", ct="1798635663", mid="2247512461", idx="1")
        self.assertEqual(resolve_identity(html), {"biz": BIZ, "mid": "2247512461", "idx": "1"})
        # 没有 var 变量时 identity 为空
        self.assertEqual(resolve_identity("<html></html>"), {})

    def test_normalize_img_url(self):
        self.assertEqual(normalize_img_url("//mmbiz.qpic.cn/a"), "https://mmbiz.qpic.cn/a")
        self.assertEqual(normalize_img_url("http://mmbiz.qpic.cn/a"), "https://mmbiz.qpic.cn/a")
        self.assertEqual(normalize_img_url("data:image/png;base64,xx"), "")
        self.assertEqual(normalize_img_url(""), "")

    def test_same_account_links_filters_dead_links(self):
        html = (
            "https://mp.weixin.qq.com/s?__biz=" + BIZ + "&mid=1&idx=1&sn=aaa&amp;scene=21 "
            "https://mp.weixin.qq.com/s?__biz=" + BIZ + "&mid=2&idx=1&scene=21 "
            "https://mp.weixin.qq.com/s?__biz=OTHER==&mid=3&idx=1&sn=bbb"
        )
        links = same_account_links(html, BIZ)
        self.assertEqual(len(links), 1)
        self.assertIn("sn=aaa", links[0])
        self.assertIn("scene=21", links[0])

    def test_text_chars_ignores_tokens(self):
        art = Article(title="t", author=None, account=None, publish_time=None, timestamp=None, url=None,
                      body="{{wx-img:0}}\n\n正文 五个字")
        self.assertEqual(art.text_chars, 5)


if __name__ == "__main__":
    unittest.main()
