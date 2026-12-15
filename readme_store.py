#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
README 缓存模块。

把项目 README 保存为 docs/readmes/<owner>__<repo>.txt，
前端在打开项目详情时按需 fetch，不进入 data.js，避免首屏数据体积膨胀。

策略（中文检测统一走 chinese_detector，不再在本文件维护汉字阈值）：
  1. 展示正文选择顺序（与执行文档第 6 节一致）：
     a) S 级命中：仓库存在明确中文文档文件（README.zh.md / README.zh-CN.md / docs/zh/...）→ 直接用；
     b) 默认 README 以中文为主（chinese_detector.text_is_zh_primary，C 级）→ 直接用默认；
     c) 否则探测中文版：解析默认 README 的语言切换链接（Markdown 与 HTML 锚点两种写法），
        再扫描链接目录 / 默认 README 所在目录 / 常见中文目录（docs/zh* 最多占 3 个探测名额）；
     d) 探测不到 → 用默认 README（可能是英文）。
  2. 只留文字：去掉 HTML 标签、注释、Markdown 图片、徽章行，保留可读文字和 Markdown 结构。
  3. 单文件上限 30000 字符，超出截断并打标记。
  4. 已存在的文件默认跳过（增量），force=True 时强制重抓覆盖。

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

from chinese_detector import (
    clean_for_detect,
    detect_chinese_signal,
    has_continuous_zh,
    is_trad_doc_path,
    is_zh_doc_path,
    text_is_zh_primary,
)

MAX_CHARS = int(os.environ.get("README_MAX_CHARS", "30000"))
TRUNC_MARK = "\n\n<!-- README_TRUNCATED -->"
CST = timezone(timedelta(hours=8))

# 中文 README 文件名候选（大小写不敏感）
ZH_README_NAMES = [
    "readme_zh.md", "readme-zh.md", "readme.zh.md",
    "readme_zh-cn.md", "readme-zh-cn.md", "readme.zh-cn.md",
    "readme_zh_cn.md", "readme.zh_cn.md",
    "readme_cn.md", "readme-cn.md", "readme.zh-hans.md", "readme-zh-hans.md",
    "readme_中文.md", "中文readme.md",
]
ZH_HINT_RE = re.compile(r"(^|[_\-.])?(zh|cn|zh[-_]?cn|zh[-_]?hans|中文)($|[_\-.])", re.I)

# README 里的语言切换链接，例如 [简体中文](docs/readme/README_zh.md)
# (?<!!) 排除图片语法 ![alt](src)
MD_LANG_LINK_RE = re.compile(r"(?<!!)\[([^\]\[]{0,40})\]\(([^)\n]{1,300})\)", re.I)
# 语言切换常写成 HTML 锚点：<a href="READMEs/README.zh-CN.md">简体中文</a>
MD_ANCHOR_LINK_RE = re.compile(r"<a\b[^>]*?href\s*=\s*[\"']([^\"']+)[\"'][^>]*>(.*?)</a\s*>", re.I | re.S)
# 简体/中文（含 chinese）；繁体在 add_lang_link 中先判定，避免「繁體中文」被「中文」误归简体
ZH_LABEL_RE = re.compile(r"(简体|简中|中文|zh[\s_\-]?cn|zh[\s_\-]?hans|^cn$|chinese)", re.I)
TRAD_LABEL_RE = re.compile(r"繁體|繁体|正體|zh[\s_\-]?(tw|hk|hant)", re.I)
# 中文 README 文件名（简体/繁体都算，繁体优先级低），大小写不敏感
ZH_FILE_RE = re.compile(r"^readme[._\-]?(zh|cn|中文|chinese)([\.\-_].*)?\.md$", re.I)
TRAD_FILE_RE = re.compile(r"(zh[\-_]?(tw|hk|hant)|繁體|繁体)", re.I)

# 中文版常见存放目录（优先级从高到低）
ZH_SEARCH_DIRS = [
    "",                 # 仓库根目录
    "docs/readme", "docs/readmes", "docs/zh", "docs/zh-cn", "docs/zh-CN",
    "READMEs", "readmes", "readme",                          # 如 READMEs/README.zh-CN.md
    "docs/i18n/zh-CN", "docs/i18n/zh", "doc", "zh", "zh-CN", ".github",
]
MAX_ZH_DIR_PROBES = 10        # 单次最多探测几个子目录，控制 API 用量
MAX_ZH_WILDCARD_DIRS = 3      # docs/zh* 通配目录最多占 3 个探测名额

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


def _api_get3(url: str, token: str, accept: str = "application/vnd.github+json",
              retries: int = 2):
    """GitHub API GET，返回 (data, headers, status)。

    status: HTTP 状态码；网络异常为 0。404/403 也会原样带回状态码，
    供调用方区分「仓库没有 README」与「限流/权限/网络失败」。
    """
    headers = {
        "User-Agent": "github-cn-readme-cache/3.0",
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
                    return content.decode("utf-8", errors="replace"), dict(resp.headers), resp.status
                try:
                    data = json.loads(content)
                except Exception:
                    data = None
                return data, dict(resp.headers), resp.status
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None, dict(e.headers), 404
            if e.code in (403, 429):
                reset = e.headers.get("X-RateLimit-Reset")
                try:
                    wait = max(0, int(reset) - int(time.time())) if reset else 0
                except (TypeError, ValueError):
                    wait = 0
                if 0 < wait <= 90 and attempt < retries:
                    time.sleep(wait + 1)
                    continue
                return None, dict(e.headers), e.code
            if attempt < retries:
                time.sleep(1)
                continue
            return None, dict(e.headers), e.code
        except Exception:
            if attempt < retries:
                time.sleep(1)
                continue
            return None, {}, 0
    return None, {}, 0


def _api_get(url: str, token: str, accept: str = "application/vnd.github+json",
             retries: int = 2):
    """兼容旧调用：返回 (data, headers)。"""
    data, headers, _status = _api_get3(url, token, accept=accept, retries=retries)
    return data, headers


def repo_zh_doc_paths(full_name: str, token: str, branch: str = "") -> list:
    """用 git tree 一次拿仓库内「中文相关」的 Markdown 路径（S 级判定 + 探测提示）。

    只保留明确中文文档路径与中文 README 文件名候选，列表很小；失败（限流/网络/截断）返回 []。
    """
    ref = branch or "HEAD"
    url = (f"https://api.github.com/repos/{full_name}/git/trees/"
           f"{urllib.parse.quote(ref, safe='')}?recursive=1")
    data, _headers, _status = _api_get3(url, token)
    if not isinstance(data, dict) or not isinstance(data.get("tree"), list):
        return []
    out = []
    for it in data["tree"]:
        if not isinstance(it, dict) or it.get("type") != "blob":
            continue
        p = it.get("path") or ""
        low = p.lower()
        if not (low.endswith(".md") or low.endswith(".markdown")):
            continue
        base = low.rsplit("/", 1)[-1]
        if is_zh_doc_path(p) or ZH_FILE_RE.match(base) or base == "中文readme.md":
            out.append(p)
    return out


def download_readme_file(full_name: str, token: str, path: str):
    """按仓库内路径下载文件原文；失败返回 None。"""
    if not path:
        return None
    url = (f"https://api.github.com/repos/{full_name}/contents/"
           f"{urllib.parse.quote(path)}")
    text, _headers, status = _api_get3(url, token, accept="application/vnd.github.raw")
    if status == 200 and isinstance(text, str) and text.strip():
        return text
    return None


def default_readme_detail(full_name: str, token: str):
    """获取默认 README 的 (path, text, error)。

    error: None=成功；"not_found"=仓库没有 README；"http_403"/"http_429"/"http_xxx"=接口失败；
           "network"=网络异常；"read_failed"=拿到元信息但正文下载失败。
    """
    url = f"https://api.github.com/repos/{full_name}/readme"
    meta, _headers, status = _api_get3(url, token)
    if not isinstance(meta, dict):
        if status == 404:
            return "", None, "not_found"
        if status == 0:
            return "", None, "network"
        return "", None, f"http_{status or 'error'}"
    path = meta.get("path") or ""
    text = None
    b64 = meta.get("content")
    if b64 and meta.get("encoding") == "base64":
        try:
            text = base64.b64decode(b64).decode("utf-8", errors="replace")
        except Exception:
            text = None
    if text is None and path:
        text = download_readme_file(full_name, token, path)
    if not isinstance(text, str):
        return path, None, "read_failed"
    return path, text, None


def default_readme_meta(full_name: str, token: str):
    """兼容旧调用：返回 (path, text)。"""
    path, text, _err = default_readme_detail(full_name, token)
    return path, text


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


def _is_zh_readme_filename(name_low: str) -> bool:
    return bool(ZH_FILE_RE.match(name_low)) or name_low == "中文readme.md"


def _probe_dirs(link_dirs, base_dir):
    """探测目录顺序：链接目录 → 默认 README 所在目录 → 常见中文目录；去重并限制 docs/zh* 名额。"""
    raw = []
    for d in list(link_dirs) + ([base_dir] if base_dir else []) + ZH_SEARCH_DIRS:
        if d not in raw:
            raw.append(d)
    limited = []
    zh_wild = 0
    for d in raw:
        if d.lower().startswith("docs/zh"):
            zh_wild += 1
            if zh_wild > MAX_ZH_WILDCARD_DIRS:
                continue
        limited.append(d)
    return limited[:MAX_ZH_DIR_PROBES]


def pick_zh_readme(full_name: str, token: str, default_text: str = None,
                   base_dir: str = "", zh_file_paths: list = None) -> dict:
    """探测中文 README，返回 {"path": str, "content": str|None, "is_zh_primary": bool}。

    - 默认 README 本身以中文为主（C 级）→ path="", content=默认正文, is_zh_primary=True
    - 探测到中文版文件 → path=仓库内路径, content=该文件正文, is_zh_primary=True
    - 找不到/下载失败 → path="", content=默认正文, is_zh_primary=False
    """
    if default_text is None:
        path0, default_text, _err = default_readme_detail(full_name, token)
        if path0 and "/" in path0 and not base_dir:
            base_dir = path0.rsplit("/", 1)[0]
    if not default_text:
        return {"path": "", "content": None, "is_zh_primary": False}

    # a) 默认 README 本身就足以作为中文正文（展示层 C 级判定）
    if text_is_zh_primary(default_text):
        return {"path": "", "content": default_text, "is_zh_primary": True}

    # b) 从默认 README 的语言切换链接直接拿中文版路径
    simp_links, trad_links, link_dirs = [], [], []

    def add_lang_link(label, raw):
        label = html.unescape(HTML_TAG_RE.sub("", label or "")).strip()
        # 先判繁体：标签含「繁體/繁体/正體/zh-tw/zh-hk/zh-hant」
        is_trad = bool(TRAD_LABEL_RE.search(label))
        is_simp = (not is_trad) and bool(ZH_LABEL_RE.search(label))
        if not is_trad and not is_simp:
            return
        path = _resolve_link(raw, base_dir)
        if not path:
            return
        low = path.lower()
        if low.endswith(".md") or low.endswith(".markdown"):
            if is_trad or TRAD_FILE_RE.search(path):
                if path not in trad_links:
                    trad_links.append(path)
            else:
                if path not in simp_links:
                    simp_links.append(path)
        else:
            d = path.rstrip("/")
            if d and d not in link_dirs:
                link_dirs.append(d)

    head = default_text[:30000]
    for m in MD_LANG_LINK_RE.finditer(head):
        add_lang_link(m.group(1), m.group(2))
    for m in MD_ANCHOR_LINK_RE.finditer(head):
        # HTML 锚点：先取 href（group 1）与标签内文字（group 2）
        add_lang_link(m.group(2), m.group(1))

    chosen = ""
    if simp_links:
        chosen = simp_links[0]
    else:
        # 文件树提示（避免额外目录探测 API）：仅接受中文 README 文件名候选
        for p in zh_file_paths or []:
            low = p.lower()
            base = low.rsplit("/", 1)[-1]
            if _is_zh_readme_filename(base) and not TRAD_FILE_RE.search(low):
                chosen = p
                break
        if not chosen:
            for p in zh_file_paths or []:
                low = p.lower()
                base = low.rsplit("/", 1)[-1]
                if _is_zh_readme_filename(base) and TRAD_FILE_RE.search(low):
                    chosen = p
                    break
    if not chosen and trad_links:
        chosen = trad_links[0]

    # c) 扫根目录 + 链接指向的目录 + 常见中文文档目录
    if not chosen:
        trad_found = ""
        for d in _probe_dirs(link_dirs, base_dir):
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
                if _is_zh_readme_filename(low):
                    hit = it.get("path", "")
                    (trad if TRAD_FILE_RE.search(low) else simp).append(hit)
            if simp:
                chosen = simp[0]
                break
            if not trad_found and trad:
                trad_found = trad[0]
        if not chosen:
            chosen = trad_found

    if not chosen:
        return {"path": "", "content": default_text, "is_zh_primary": False}
    content = download_readme_file(full_name, token, chosen)
    if content:
        return {"path": chosen, "content": content, "is_zh_primary": True}
    # 链接或探测到的中文文件下载失败 → 回落默认 README
    return {"path": "", "content": default_text, "is_zh_primary": False}


def inspect_repo(full_name: str, description: str, token: str, default_branch: str = "") -> dict:
    """对一个仓库执行统一中文检测（入选层），返回 {"result", "source", "zh_paths", "readme_error"}。

    流程：
      1. git tree 取中文文档路径；命中 S 级则免拉 README，直接 positive
      2. 拉默认 README，调用 detect_chinese_signal（S/A/B/C 分层 + 语言区分）
      3. negative 时再用 pick_zh_readme 探测中文版文件，探到且含连续中文则
         chinese_source="readme_zh_file"
    任何接口失败都由 detect_chinese_signal 返回 retry_pending，不写负缓存。
    """
    zh_paths = repo_zh_doc_paths(full_name, token, default_branch)
    if any(is_zh_doc_path(p) for p in zh_paths):
        result = detect_chinese_signal(full_name, description, None, zh_paths)
        return {"result": result, "source": "S", "zh_paths": zh_paths, "readme_error": None}

    readme_path, readme_text, error = default_readme_detail(full_name, token)
    result = detect_chinese_signal(full_name, description, readme_text, zh_paths)
    source = None
    if result["status"] == "positive":
        source = result["signal_level"] or "B"
    elif result["status"] == "negative":
        base_dir = readme_path.rsplit("/", 1)[0] if "/" in readme_path else ""
        try:
            pick = pick_zh_readme(full_name, token, default_text=readme_text,
                                  base_dir=base_dir, zh_file_paths=zh_paths)
        except Exception:
            pick = {}
        if pick.get("path") and pick.get("content"):
            clean = clean_for_detect(pick["content"])
            if has_continuous_zh(clean):
                result = dict(result)
                result.update({"has_chinese": True, "status": "positive",
                               "reason": "zh_readme_file", "signal_level": None})
                source = "readme_zh_file"
    return {"result": result, "source": source, "zh_paths": zh_paths, "readme_error": error}


def _write_cleaned(full_name: str, target: Path, text: str, status: str) -> tuple:
    cleaned = clean_readme(text)
    if not cleaned.strip():
        return (full_name, "empty", 0)
    if len(cleaned) > MAX_CHARS:
        cleaned = cleaned[:MAX_CHARS] + TRUNC_MARK
    target.write_text(cleaned, encoding="utf-8")
    return (full_name, status, len(cleaned))


def fetch_one(full_name: str, out_dir: Path, token: str, force: bool = False) -> tuple:
    """抓一个项目的 README（中文优先），清洗后落盘，返回 (name, status, size)。

    status: cached / zh / en / no_readme / empty / error
    """
    target = out_dir / readme_filename(full_name)
    if not force and target.exists() and target.stat().st_size > 0:
        return (full_name, "cached", target.stat().st_size)

    zh_paths = repo_zh_doc_paths(full_name, token)

    # 1) S 级命中：直接使用中文文档文件
    zh_docs = [p for p in zh_paths if is_zh_doc_path(p)]
    if zh_docs:
        zh_docs.sort(key=lambda p: (is_trad_doc_path(p), p.count("/"), p))
        content = download_readme_file(full_name, token, zh_docs[0])
        if content:
            return _write_cleaned(full_name, target, content, "zh")

    # 2) 默认 README 以中文为主 → 直接用
    readme_path, default_text, err = default_readme_detail(full_name, token)
    if default_text is None:
        if err == "not_found":
            return (full_name, "no_readme", 0)
        return (full_name, "error", 0)
    base_dir = readme_path.rsplit("/", 1)[0] if "/" in readme_path else ""
    if text_is_zh_primary(default_text):
        return _write_cleaned(full_name, target, default_text, "zh")

    # 3) 探测中文版文件
    try:
        pick = pick_zh_readme(full_name, token, default_text=default_text,
                              base_dir=base_dir, zh_file_paths=zh_paths)
    except Exception:
        pick = {}
    if pick.get("path") and pick.get("content"):
        return _write_cleaned(full_name, target, pick["content"], "zh")

    # 4) 找不到 → 默认 README（可能英文，前端会标注「中文版未找到」）
    return _write_cleaned(full_name, target, default_text, "en")


def save_readmes(names, out_dir: Path, token: str, max_workers: int = 3,
                 force: bool = False) -> dict:
    """保存 README：默认增量跳过已有；force=True 强制覆盖。

    返回 stats；其中 stats["langs"] = {full_name: "zh"|"en"} 仅记录本次实际抓取的正文语言。
    """
    out_dir = Path(out_dir) / "readmes"
    out_dir.mkdir(parents=True, exist_ok=True)

    todo, seen = [], set()
    langs = {}
    for name in names:
        if not name or name in seen:
            continue
        seen.add(name)
        target = out_dir / readme_filename(name)
        if force or not (target.exists() and target.stat().st_size > 0):
            todo.append(name)
        else:
            # 缓存命中的也识别一次正文语言（本地读文件，几乎零成本），
            # 供数据记录回写 readme_lang，用于前端「中文版未找到」标注
            try:
                cached_text = target.read_text(encoding="utf-8").replace(TRUNC_MARK, "")
                langs[name] = "zh" if text_is_zh_primary(cached_text) else "en"
            except Exception:
                pass

    stats = {"cached": len(seen) - len(todo), "ok": 0}
    if not todo:
        log(f"README 缓存命中 {stats['cached']} 个，无需新抓取"
            f"（中文正文 {sum(1 for v in langs.values() if v == 'zh')}，"
            f"英文正文 {sum(1 for v in langs.values() if v == 'en')}）")
        stats["langs"] = langs
        return stats

    log(f"待抓 README {len(todo)} 个（缓存命中 {stats['cached']} 个，强制={force}）")
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(fetch_one, n, out_dir, token, force) for n in todo]
        for future in as_completed(futures):
            try:
                name, status, _size = future.result()
            except Exception:
                status = "error"
                name = ""
            stats[status] = stats.get(status, 0) + 1
            if name and status in ("zh", "en"):
                langs[name] = status
    stats["langs"] = langs
    scalar = ", ".join(f"{k}={v}" for k, v in sorted(stats.items()) if isinstance(v, int))
    log("README 抓取完成：" + scalar + f"（中文正文 {sum(1 for v in langs.values() if v == 'zh')}，"
        f"英文正文 {sum(1 for v in langs.values() if v == 'en')}）")
    return stats
