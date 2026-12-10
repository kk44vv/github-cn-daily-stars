#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
README 缓存模块。

把项目 README 保存为 docs/readmes/<owner>__<repo>.txt，
前端在打开项目详情时按需 fetch，不进入 data.js，避免首屏数据体积膨胀。

用 .txt 而非 .md，是为了绕过 GitHub Pages 的 Jekyll 转换，保证前端拿到原文。
已存在的文件不会重复抓取，因此每天/每周任务只补新增项目。
"""

import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

MAX_CHARS = int(os.environ.get("README_MAX_CHARS", "30000"))
TRUNC_MARK = "\n\n<!-- README_TRUNCATED -->"
CST = timezone(timedelta(hours=8))


def log(msg: str) -> None:
    print(f"[readme {datetime.now(CST).strftime('%H:%M:%S')}] {msg}",
          file=sys.stderr, flush=True)


def readme_filename(full_name: str) -> str:
    """owner/repo -> owner__repo.txt（GitHub 项目名不含 / 以外的路径分隔符）。"""
    return full_name.replace("/", "__", 1) + ".txt"


def fetch_one(full_name: str, out_dir: Path, token: str) -> tuple:
    """抓一个项目的 README 并落盘，返回 (name, status, size)。"""
    target = out_dir / readme_filename(full_name)
    if target.exists() and target.stat().st_size > 0:
        return (full_name, "cached", target.stat().st_size)

    url = f"https://api.github.com/repos/{full_name}/readme"
    headers = {
        "User-Agent": "github-cn-readme-cache/1.0",
        "Accept": "application/vnd.github.raw",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=25) as resp:
                text = resp.read().decode("utf-8", errors="replace")
            if not text.strip():
                return (full_name, "empty", 0)
            truncated = len(text) > MAX_CHARS
            if truncated:
                text = text[:MAX_CHARS] + TRUNC_MARK
            target.write_text(text, encoding="utf-8")
            return (full_name, "ok", len(text))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return (full_name, "no_readme", 0)
            if e.code in (403, 429):
                reset = e.headers.get("X-RateLimit-Reset")
                try:
                    wait = max(0, int(reset) - int(time.time())) if reset else 0
                except (TypeError, ValueError):
                    wait = 0
                if 0 < wait <= 60 and attempt < 2:
                    time.sleep(wait + 1)
                    continue
                return (full_name, "rate_limited", 0)
            if attempt < 2:
                time.sleep(1)
                continue
            return (full_name, f"http_{e.code}", 0)
        except Exception:
            if attempt < 2:
                time.sleep(1)
                continue
            return (full_name, "error", 0)
    return (full_name, "error", 0)


def save_readmes(names, out_dir: Path, token: str, max_workers: int = 3) -> dict:
    """增量保存 README：已有文件直接跳过。"""
    out_dir = Path(out_dir) / "readmes"
    out_dir.mkdir(parents=True, exist_ok=True)

    todo, seen = [], set()
    for name in names:
        if not name or name in seen:
            continue
        seen.add(name)
        target = out_dir / readme_filename(name)
        if not (target.exists() and target.stat().st_size > 0):
            todo.append(name)

    stats = {"cached": len(seen) - len(todo), "ok": 0, "skip": 0}
    if not todo:
        log(f"README 缓存命中 {stats['cached']} 个，无需新抓取")
        return stats

    log(f"待抓 README {len(todo)} 个（缓存命中 {stats['cached']} 个）")
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(fetch_one, n, out_dir, token) for n in todo]
        for future in as_completed(futures):
            try:
                _, status, _size = future.result()
            except Exception:
                status = "error"
            stats[status] = stats.get(status, 0) + 1
    log("README 抓取完成：" + ", ".join(f"{k}={v}" for k, v in sorted(stats.items())))
    return stats
