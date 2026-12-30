"""命令行入口：wxalbum / python -m wxalbum"""

from __future__ import annotations

import argparse
import os
import re

from . import __version__
from .crawler import ALBUM_API, Archiver
from .http import HttpClient

EPILOG = f"""\
示例：
  # 1) 给一篇合集里的文章，自动发现合集并全量归档（图片同时下载到本地）
  wxalbum 'https://mp.weixin.qq.com/s/xxxx' -o output/某公众号

  # 2) 种子页被拦或没有种子：直接指定公众号和合集
  wxalbum --biz 'MzA5OTcyNzM1MQ==' --album 1505408485298126848 -o output/某公众号

  # 3) 增量更新（挂在 cron 里，每周跑一次；没有新文章时只发列表请求）
  wxalbum 'https://mp.weixin.qq.com/s/xxxx' -o output/某公众号 --update

  # 4) 只要文字、不要把图片下载到本地（保留远程图片链接 / 完全不要图片）
  wxalbum 'https://mp.weixin.qq.com/s/xxxx' -o output/某公众号 --images remote
  wxalbum 'https://mp.weixin.qq.com/s/xxxx' -o output/某公众号 --images none

  # 5) 想把同一公众号的其它合集/文章也扒下来
  wxalbum 'https://mp.weixin.qq.com/s/xxxx' -o output/某公众号 --follow

  # 6) 按日期范围只抓一段
  wxalbum 'https://mp.weixin.qq.com/s/xxxx' -o output/某公众号 --since 2026-01-01 --until 2026-06-30

说明：
  - 中断后重新运行同一条命令即可续跑：已完成（正文和图片都在）的文章自动跳过；
  - 遇到微信验证页时，会在系统浏览器打开被拦的文章页，请手动通过验证，
    脚本每 15 秒探测一次、放行后立刻继续（--no-assist 可关闭此行为）；
  - 合集接口：{ALBUM_API}?action=getalbum&__biz=<biz>&album_id=<id>&count=20&f=json
"""


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="wxalbum",
        description="微信公众号合集归档：断点续跑 · 人工过验证 · 原图本地化 · 保留排版的 Markdown",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=EPILOG,
    )
    ap.add_argument("url", nargs="?", help="该公众号任意一篇文章的 URL（与 --biz/--album 至少给一组）")
    ap.add_argument("-o", "--out", default="output", help="输出目录（默认 output）")
    ap.add_argument("--biz", help="公众号 __biz；种子页被拦时用它继续")
    ap.add_argument("--album", action="append", default=[], help="合集 album_id，可重复；默认用种子页里出现的合集")

    ap.add_argument("--images", choices=["download", "remote", "none"], default="download",
                    help="图片处理：download=下载原图到本地并插入正文（默认）；remote=保留远程链接；none=不要图片")
    ap.add_argument("--follow", action="store_true", help="继续发现文章页里的其他合集同号文章（默认只抓种子页的合集）")
    ap.add_argument("--update", action="store_true", help="增量模式：合集从新到旧翻，整页都已完成就停")
    ap.add_argument("--since", help="只抓该日期及以后发布的文章（YYYY-MM-DD，本地时区）")
    ap.add_argument("--until", help="只抓该日期及以前发布的文章（YYYY-MM-DD）")
    ap.add_argument("--limit", type=int, default=0, help="本次最多抓取多少篇（0=不限），其余留给下次续跑")

    ap.add_argument("--delay-min", type=float, default=2.0, help="每篇文章之间的最小间隔秒数（默认 2）")
    ap.add_argument("--delay-max", type=float, default=4.0, help="每篇文章之间的最大间隔秒数（默认 4）")

    ap.add_argument("--no-assist", action="store_true", help="遇到验证页不打开浏览器请人协助，只按 --block-wait 等待")
    ap.add_argument("--verify-wait", type=int, default=300, help="人工验证的最长等待秒数（默认 300）")
    ap.add_argument("--block-wait", type=int, default=600, help="验证超时后的冷却等待秒数（默认 600）")
    ap.add_argument("--max-blocks", type=int, default=3, help="单篇最多被拦几次后放弃（默认 3）")

    ap.add_argument("--timeout", type=int, default=30, help="单次请求超时秒数（默认 30）")
    ap.add_argument("--retries", type=int, default=3, help="单次请求失败重试次数（默认 3）")
    ap.add_argument("--cookie", default=os.environ.get("WECHAT_COOKIE"), help="可选 Cookie（默认读环境变量 WECHAT_COOKIE）")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.url and not (args.biz and args.album):
        ap.error("请提供文章 URL，或同时给出 --biz 与 --album")
    for name in ("since", "until"):
        value = getattr(args, name)
        if value and not re.match(r"^\d{4}-\d{2}-\d{2}$", value):
            ap.error(f"--{name} 格式应为 YYYY-MM-DD")
    if args.delay_min > args.delay_max:
        ap.error("--delay-min 不能大于 --delay-max")

    client = HttpClient(timeout=args.timeout, retries=args.retries, cookie=args.cookie)
    arch = Archiver(
        args.out,
        client,
        images=args.images,
        follow=args.follow,
        update=args.update,
        since=args.since,
        until=args.until,
        limit=args.limit,
        delay=(args.delay_min, args.delay_max),
        assist=not args.no_assist,
        verify_wait=args.verify_wait,
        block_wait=args.block_wait,
        max_blocks=args.max_blocks,
    )
    try:
        arch.load()
        arch.seed(url=args.url, biz=args.biz, albums=args.album)
    except SystemExit as exc:
        print(f"错误：{exc}", flush=True)
        return 1
    arch.run()
    return 2 if arch.failed else 0
