"""落盘层：文件名清洗、Markdown 渲染、原子写、索引生成。"""

from __future__ import annotations

import json
import os
import re
import time
from typing import Callable

from .parser import Article, COVER_TOKEN_RE, IMG_TOKEN_RE

_ILLEGAL = re.compile(r'[\\/:*?"<>|\s]+')


def slug(title: str | None, limit: int = 60) -> str:
    """把标题变成安全的文件名片段（保留中文，空白/非法字符换成 _）。"""
    s = _ILLEGAL.sub("_", (title or "untitled").strip())
    s = s.strip("._ ")[:limit].rstrip("._ ")
    return s or "untitled"


def day_of(create_time, publish_time: str | None = None) -> str:
    """YYYYMMDD：优先用发布时间戳，其次 publish_time 字符串，最后 nodate。"""
    try:
        return time.strftime("%Y%m%d", time.localtime(int(create_time)))
    except (TypeError, ValueError, OSError, OverflowError):
        pass
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", publish_time or "")
    if m:
        return f"{m.group(1)}{m.group(2)}{m.group(3)}"
    return "nodate"


def md_target(path: str) -> str:
    """Markdown 链接目标：含空格或 ASCII 括号时用尖括号包起来。"""
    return f"<{path}>" if any(c in path for c in " ()<>") else path


def atomic_write_text(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def atomic_write_json(path: str, data) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=1) + "\n")


def render_markdown(
    article: Article,
    image_md: Callable[[int], str],
    cover_md: Callable[[int], str],
) -> str:
    """头部（标题 + 公众号/作者/发布时间/原文）+ 正文。

    image_md(i) / cover_md(j) 返回对应图片的 markdown 片段（已含 ![]()，或空串表示省略）。
    """
    lines: list[str] = []
    if article.title:
        lines += [f"# {article.title}", ""]
    meta = []
    if article.account:
        meta.append(f"公众号: {article.account}")
    if article.author and article.author != article.account:
        meta.append(f"作者: {article.author}")
    if article.publish_time:
        meta.append(f"发布时间: {article.publish_time}")
    if article.url:
        meta.append(f"原文: {article.url}")
    if meta:
        lines += [" / ".join(meta), ""]

    body = IMG_TOKEN_RE.sub(lambda m: image_md(int(m.group(1))), article.body)
    body = COVER_TOKEN_RE.sub(lambda m: cover_md(int(m.group(1))), body)
    body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return "\n".join(lines) + "\n" + body + "\n"


def _cell(value: str | None) -> str:
    return (value or "").replace("|", "\\|").replace("\n", " ")


def write_index(out_dir: str, entries: list[dict], heading: str = "文章索引") -> str:
    """生成 index.md（按发布时间倒序的目录表），返回文件路径。"""
    rows = [e for e in entries if e.get("file") and os.path.exists(os.path.join(out_dir, e["file"]))]
    rows.sort(key=lambda e: int(e.get("create_time") or 0), reverse=True)
    lines = [
        f"# {heading}",
        "",
        f"共 {len(rows)} 篇 · 更新于 {time.strftime('%Y-%m-%d %H:%M')}",
        "",
        "| # | 日期 | 标题 | 图片 |",
        "|---:|---|---|---:|",
    ]
    for i, e in enumerate(rows, 1):
        ct = e.get("create_time")
        date = time.strftime("%Y-%m-%d", time.localtime(int(ct))) if ct else ""
        target = md_target(e["file"])
        lines.append(f"| {i} | {date} | [{_cell(e.get('title'))}]({target}) | {e.get('image_count', 0)} |")
    lines.append("")
    path = os.path.join(out_dir, "index.md")
    atomic_write_text(path, "\n".join(lines))
    return path
