#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
README 缓存模块。

把项目 README 保存为 docs/readmes/<owner>__<repo>.txt，
前端在打开项目详情时按需 fetch，不进入 data.js，避免首屏数据体积膨胀。

策略：
  1. 中文优先，三级探测：
     a) 默认 README 本身已是中文（前 4000 字含 >=30 个汉字）→ 直接用，不再探测；
     b) 解析默认 README 里的语言切换链接（如 [简体中文](docs/readme/README_zh.md)）；
     c) 扫描根目录及 docs/、docs/readme/ 等常见子目录里的中文 README 文件。
     只有简体/中文版优先，其次繁体，都没有才用默认 README。
  2. 只留文字：去掉 HTML 标签（<div>/<img>/<table> 等）、HTML 注释、Markdown 图片、
     徽章行，只保留可读文字和 Markdown 文本结构（标题/列表/代码块/链接）。
  3. 单文件上限 30000 字符，超出部分截断并打标记。
  4. 已存在的文件默认跳过（增量），force=True 时强制重抓覆盖（用于批量补齐/清洗升级）。

用 .txt 而非 .md，是为了绕过 GitHub Pages 的 Jekyll 转换，保证前端拿到原文。
"""

import base64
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
CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")

# 默认 README 本身是否已含足够中文：前 4000 字 >= 30 个汉字
CN_ENOUGH_CHARS = 4000
CN_ENOUGH_HAN = 30

# README 里的语言切换链接，例如 [简体中文](docs/readme/README_zh.md)
MD_LANG_LINK_RE = re.compile(r"\[([^\]]{0,40})\]\(([^)]{1,300})\)", re.I)
# 语言切换常写成 HTML 锚点：<a href="READMEs/README.zh-CN.md">简体中文</a>
MD_ANCHOR_LINK_RE = re.compile(r"<a\b[^>]*?href\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</a\s*>", re.I | re.S)
ZH_LABEL_RE = re.compile(r"(简体|简中|中文|zh[\s_\-]?cn|zh[\s_\-]?hans|^cn$)", re.I)
TRAD_LABEL_RE = re.compile(r"繁體|繁体|zh[\s_\-]?(tw|hk|hant)", re.I)
# 中文 README 文件名（简体/繁体都算，繁体优先级低）
ZH_FILE_RE = re.compile(r"^readme[._\-]?(zh|cn|中文)([\.\-_].*)?\.md$", re.I)
TRAD_FILE_RE = re.compile(r"(zh[\-_]?(tw|hk|hant)|繁體|繁体)", re.I)

# 中文版常见存放目录（优先级从高到低）
ZH_SEARCH_DIRS = [
    "",                 # 仓库根目录
    "docs/readme", "docs/readmes", "docs/zh", "docs/zh-cn", "docs/zh-CN",
    "READMEs", "readmes", "readme",                          # 如 READMEs/README.zh-CN.md
    "docs/i18n/zh-CN", "docs/i18n/zh", "doc", "zh", "zh-CN", ".github",
]
MAX_ZH_DIR_PROBES = 10  # 单次最多探测几个子目录，控制 API 用量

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


def strip_front_matter(text: str) -> str:
    """去掉开头的 YAML front matter；它会让 GitHub Pages 的 Jekyll 误处理并返回 404。"""
    if not text or not text.startswith("---"):
        return text
    end = text.find("\n---", 3)
    if end < 0:
        return text
    block = text[3:end]
    # 只有确实像 YAML 键值块才当作 front matter，避免误删开头的水平分隔线
    if not re.search(r"^\s*[\w\-]+\s*:", block, re.M):
        return text
    pos = end + 4
    if pos < len(text) and text[pos] == "\n":
        pos += 1
    return text[pos:]


def clean_readme(text: str) -> str:
    """把 README 清洗成纯文字（保留 Markdown 文本结构），去掉标签与图片。"""
    if not text:
        return ""
    text = strip_front_matter(text)             # 去 YAML front matter，避免 Pages 404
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


def _cjk_count(text: str, limit: int = CN_ENOUGH_CHARS) -> int:
    return len(CJK_RE.findall((text or "")[:limit]))


def _norm_local_path(raw: str) -> str:
    """把 README 里的链接转成仓库内相对路径；外链或越界路径返回空串。"""
    if not raw:
        return ""
    p = urllib.parse.unquote(raw.strip().split("#")[0].split("?")[0].strip())
    p = p.lstrip("<").rstrip(">").strip()
    if re.match(r"^[a-z][a-z0-9+.-]*:", p, re.I) or p.startswith("//"):
        return ""                      # http/https/mailto 等外链
    while p.startswith("./"):
        p = p[2:]
    if p.startswith("/"):
        p = p[1:]
    if not p or ".." in p.split("/"):
        return ""
    return p


def _resolve_link(raw: str, base_dir: str = "") -> str:
    """把 README 里的相对链接解析成仓库内路径：相对于默认 README 所在目录。"""
    s = (raw or "").strip()
    absolute = s.startswith("/")
    p = _norm_local_path(s)
    if not p:
        return ""
    if base_dir and not absolute:
        p = base_dir.rstrip("/") + "/" + p
    return p


def default_readme_meta(full_name: str, token: str):
    """一次 API 拿到默认 README 的仓库内路径与正文：返回 (path, text)。

    path 用来把 README 里的相对语言链接解析成仓库路径——
    有些仓库的默认 README 不在根目录（如 docs/README.md、.github/README.md），
    里面的 [简体中文](README_CN.md) 实际位于 docs/README_CN.md。
    """
    url = f"https://api.github.com/repos/{full_name}/readme"
    meta, _ = _api_get(url, token)
    if not isinstance(meta, dict):
        return "", None
    path = meta.get("path") or ""
    text = None
    b64 = meta.get("content")
    if b64 and meta.get("encoding") == "base64":
        try:
            text = base64.b64decode(b64).decode("utf-8", errors="replace")
        except Exception:
            text = None
    if text is None and path:
        text, _ = _api_get(
            f"https://api.github.com/repos/{full_name}/contents/{urllib.parse.quote(path)}",
            token, accept="application/vnd.github.raw")
    return path, text


def pick_zh_readme(full_name: str, token: str, default_text: str = None,
                   base_dir: str = "") -> str:
    """返回应优先使用的中文 README 路径；默认 README 已是中文或找不到时返回空串。"""
    if default_text is None:
        path0, default_text = default_readme_meta(full_name, token)
        if path0 and "/" in path0 and not base_dir:
            base_dir = path0.rsplit("/", 1)[0]
    if not default_text:
        return ""
    # a) 默认 README 本身就是中文，不必再探测（已是中文的不用处理）
    if _cjk_count(default_text) >= CN_ENOUGH_HAN:
        return ""

    # b) 从默认 README 的语言切换链接直接拿中文版路径
    #    两种写法都要认：Markdown [简体中文](path) 与 HTML <a href="path">简体中文</a>
    simp_links, trad_links, link_dirs = [], [], []

    def add_lang_link(label, raw):
        label = html.unescape(HTML_TAG_RE.sub("", label or "")).strip()
        zh_label = bool(ZH_LABEL_RE.search(label))
        trad_label = bool(TRAD_LABEL_RE.search(label))
        if not zh_label and not trad_label:
            return
        path = _resolve_link(raw, base_dir)
        if not path:
            return
        if path.lower().endswith(".md"):
            bucket = trad_links if (trad_label or TRAD_FILE_RE.search(path)) else simp_links
            if path not in bucket:
                bucket.append(path)
        else:
            d = path.rstrip("/")
            if d and d not in link_dirs:
                link_dirs.append(d)

    head = default_text[:30000]
    for m in MD_LANG_LINK_RE.finditer(head):
        add_lang_link(m.group(1), m.group(2))
    for m in MD_ANCHOR_LINK_RE.finditer(head):
        add_lang_link(m.group(2), m.group(1))
    if simp_links:
        return simp_links[0]

    # c) 扫根目录 + 链接指向的目录 + 常见中文文档目录
    probe_dirs = []
    for d in link_dirs + ([base_dir] if base_dir else []) + ZH_SEARCH_DIRS:
        if d not in probe_dirs:
            probe_dirs.append(d)
    probe_dirs = probe_dirs[:MAX_ZH_DIR_PROBES]
    trad_found = ""
    for d in probe_dirs:
        url = (f"https://api.github.com/repos/{full_name}/contents/{urllib.parse.quote(d)}"
               if d else f"https://api.github.com/repos/{full_name}/contents/")
        items, _ = _api_get(url, token)
        if not isinstance(items, list):
            continue
        simp, trad = [], []
        for it in items:
            if not isinstance(it, dict) or it.get("type") != "file":
                continue
            low = it.get("name", "").lower()
            if ZH_FILE_RE.match(low) or low == "中文readme.md":
                hit = it.get("path", "")
                (trad if TRAD_FILE_RE.search(low) else simp).append(hit)
        if simp:
            return simp[0]
        if not trad_found and trad:
            trad_found = trad[0]
    return trad_found


def fetch_one(full_name: str, out_dir: Path, token: str, force: bool = False) -> tuple:
    """抓一个项目的 README（中文优先），清洗后落盘，返回 (name, status, size)。"""
    target = out_dir / readme_filename(full_name)
    if not force and target.exists() and target.stat().st_size > 0:
        return (full_name, "cached", target.stat().st_size)

    # 先抓默认 README（含其在仓库内的路径）：既能判断是否已是中文，
    # 也能按所在目录解析语言切换链接、兜底探测时优先扫它旁边
    readme_path, default_text = default_readme_meta(full_name, token)
    if default_text is None:
        return (full_name, "no_readme", 0)
    base_dir = readme_path.rsplit("/", 1)[0] if "/" in readme_path else ""
    path = pick_zh_readme(full_name, token, default_text, base_dir=base_dir)
    text = default_text
    if path:
        zh_text, _ = _api_get(
            f"https://api.github.com/repos/{full_name}/contents/{urllib.parse.quote(path)}",
            token, accept="application/vnd.github.raw")
        if zh_text:
            text = zh_text
        else:
            path = ""       # 抓不到中文版则回退默认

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
