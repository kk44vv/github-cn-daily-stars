#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
README 缓存模块。

把项目 README 保存为 docs/readmes/<owner>__<repo>.txt，
前端在打开项目详情时按需 fetch，不进入 data.js，避免首屏数据体积膨胀。

策略：
  1. 中文优先：先看仓库根目录有没有中文版 README（README_zh.md / README_CN.md /
     README.zh-CN.md 等），有就用它；没有才用默认 README。
  2. 只留文字：去掉 HTML 标签（<div>/<img>/<table> 等）、HTML 注释、Markdown 图片、
     徽章行，只保留可读文字和 Markdown 文本结构（标题/列表/代码块/链接）。
  3. 单文件上限 30000 字符，超出部分截断并打标记。
  4. 已存在的文件默认跳过（增量），force=True 时强制重抓覆盖（用于批量补齐/清洗升级）。

用 .txt 而非 .md，是为了绕过 GitHub Pages 的 Jekyll 转换，保证前端拿到原文。
"""

import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_CHARS = int(os.environ.get("README_MAX_CHARS", "30000"))
TRUNC_MARK = "\n\n<!-- README_TRUNCATED -->"
CST = timezone(timedelta(hours=8))

# 中文 README 文件名候选（按优先级），大小写不敏感
ZH_README_NAMES = [
    "readme_zh.md", "readme-zh.md", "readme.zh.md",
    "readme_zh-cn.md", "readme-zh-cn.md", "readme.zh-cn.md",
    "readme_zh_cn.md", "readme.zh_cn.md",
    "readme_cn.md", "readme-cn.md", "readme.zh-hans.md", "readme-zh-hans.md",
    "readme_中文.md", "中文readme.md",
]
ZH_HINT_RE = re.compile(r"(^|[_\-.])?(zh|cn|zh[-_]?cn|zh[-_]?hans|中文)($|[_\-.])", re.I)

# 需要清洗的 HTML 块（脚本/样式整体丢弃）
HTML_BLOCK_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)
HTML_TAG_RE = re.compile(r"<[^>]+>")
HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
# Markdown 图片：![alt](url) 与 ![alt][ref]，以及引用定义里的图片
MD_IMAGE_INLINE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
MD_IMAGE_REF_RE = re.compile(r"!\[[^\]]*\]\[[^\]]*\]")
# 链接引用定义行（[1]: url），多为图片源；统一清掉避免残留图片地址
MD_REF_DEF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*\S+.*$")
# 空文字链接 [](url)：徽章去图后的残留
MD_EMPTY_LINK_RE = re.compile(r"\[\s*\]\([^)]*\)")


def log(msg: str) -> None:
    print(f"[readme {datetime.now(CST).strftime('%H:%M:%S')}] {msg}",
          file=sys.stderr, flush=True)


def readme_filename(full_name: str) -> str:
    """owner/repo -> owner__repo.txt"""
    return full_name.replace("/", "__", 1) + ".txt"


def clean_readme(text: str) -> str:
    """把 README 清洗成纯文字（保留 Markdown 文本结构），去掉标签与图片。"""
    if not text:
        return ""
    text = HTML_BLOCK_RE.sub("", text)          # 丢弃 script/style 整块
    text = HTML_COMMENT_RE.sub("", text)        # 丢弃 HTML 注释
    text = MD_IMAGE_INLINE_RE.sub("", text)     # 丢弃 Markdown 图片
    text = MD_IMAGE_REF_RE.sub("", text)
    text = HTML_TAG_RE.sub("", text)            # 丢弃所有 HTML 标签，保留内部文字
    text = MD_EMPTY_LINK_RE.sub("", text)       # 丢弃徽章残留的空链接
    text = re.sub(r"\[\s*\]\s*", "", text)      # 丢弃残留的空方括号
    text = html.unescape(text)                  # &amp; &lt; &nbsp; 等还原为文字

    out = []
    blank = 0
    for line in text.splitlines():
        line = line.rstrip()
        # 去掉清洗后只剩空白/孤立符号的空壳行（原徽章行）
        if not line.strip():
            blank += 1
            if blank <= 1:
                out.append("")
            continue
        # 去掉「[]()」「[]」这类图片移除后残留的空链接壳
        if re.fullmatch(r"[\s\[\]()]+", line):
            continue
        # 去掉 [1]: url 形式的引用定义（图片地址残留）
        if MD_REF_DEF_RE.match(line):
            continue
        blank = 0
        out.append(line)
    result = "\n".join(out).strip()
    # 压缩连续空行的残留（最多一个空行）
    result = re.sub(r"\n{3,}", "\n\n", result)
    return result


def _api_get(url: str, token: str, accept: str = "application/vnd.github+json",
             retries: int = 2):
    headers = {
        "User-Agent": "github-cn-readme-cache/2.0",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=25) as resp:
                content = resp.read()
                if accept == "application/vnd.github.raw":
                    return content.decode("utf-8", errors="replace"), dict(resp.headers)
                return json.loads(content), dict(resp.headers)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None, dict(e.headers)
            if e.code in (403, 429):
                reset = e.headers.get("X-RateLimit-Reset")
                try:
                    wait = max(0, int(reset) - int(time.time())) if reset else 0
                except (TypeError, ValueError):
                    wait = 0
                if 0 < wait <= 90 and attempt < retries:
                    time.sleep(wait + 1)
                    continue
                return None, dict(e.headers)
            if attempt < retries:
                time.sleep(1)
                continue
            return None, dict(e.headers)
        except Exception:
            if attempt < retries:
                time.sleep(1)
                continue
            return None, {}
    return None, {}


def pick_zh_readme(full_name: str, token: str) -> str:
    """返回优先使用的 README 路径；找不到中文版则用默认（返回空串走 /readme）。"""
    # 列仓库根目录，找中文 README 文件
    items, _ = _api_get(f"https://api.github.com/repos/{full_name}/contents/", token)
    if not isinstance(items, list):
        return ""
    names = {i.get("name", ""): i.get("path", "") for i in items
             if isinstance(i, dict) and i.get("type") == "file"}
    lower_map = {k.lower(): (k, v) for k, v in names.items()}
    for candidate in ZH_README_NAMES:
        hit = lower_map.get(candidate)
        if hit:
            return hit[1]
    # 兜底：任意含 zh/cn/中文 提示且以 readme 开头的文件
    for key, (_orig, path) in lower_map.items():
        if key.startswith("readme") and ZH_HINT_RE.search(key):
            return path
    return ""


def fetch_one(full_name: str, out_dir: Path, token: str, force: bool = False) -> tuple:
    """抓一个项目的 README（中文优先），清洗后落盘，返回 (name, status, size)。"""
    target = out_dir / readme_filename(full_name)
    if not force and target.exists() and target.stat().st_size > 0:
        return (full_name, "cached", target.stat().st_size)

    path = pick_zh_readme(full_name, token)
    if path:
        url = f"https://api.github.com/repos/{full_name}/contents/{urllib.parse.quote(path)}"
        accept = "application/vnd.github.raw"
    else:
        url = f"https://api.github.com/repos/{full_name}/readme"
        accept = "application/vnd.github.raw"

    text, _hdr = _api_get(url, token, accept=accept)
    if text is None:
        # 中文版可能带了但抓取失败，退回默认 README 再试一次
        if path:
            text, _hdr = _api_get(f"https://api.github.com/repos/{full_name}/readme",
                                  token, accept=accept)
    if text is None:
        return (full_name, "no_readme", 0)

    cleaned = clean_readme(text)
    if not cleaned.strip():
        return (full_name, "empty", 0)
    truncated = len(cleaned) > MAX_CHARS
    if truncated:
        cleaned = cleaned[:MAX_CHARS] + TRUNC_MARK
    target.write_text(cleaned, encoding="utf-8")
    return (full_name, "zh" if path else "en", len(cleaned))


def save_readmes(names, out_dir: Path, token: str, max_workers: int = 3,
                 force: bool = False) -> dict:
    """保存 README：默认增量跳过已有；force=True 强制覆盖（清洗升级/批量补齐）。"""
    out_dir = Path(out_dir) / "readmes"
    out_dir.mkdir(parents=True, exist_ok=True)

    todo, seen = [], set()
    for name in names:
        if not name or name in seen:
            continue
        seen.add(name)
        target = out_dir / readme_filename(name)
        if force or not (target.exists() and target.stat().st_size > 0):
            todo.append(name)

    stats = {"cached": len(seen) - len(todo), "ok": 0}
    if not todo:
        log(f"README 缓存命中 {stats['cached']} 个，无需新抓取")
        return stats

    log(f"待抓 README {len(todo)} 个（缓存命中 {stats['cached']} 个，强制={force}）")
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(fetch_one, n, out_dir, token, force) for n in todo]
        for future in as_completed(futures):
            try:
                _, status, _size = future.result()
            except Exception:
                status = "error"
            stats[status] = stats.get(status, 0) + 1
    log("README 抓取完成：" + ", ".join(f"{k}={v}" for k, v in sorted(stats.items())))
    return stats
