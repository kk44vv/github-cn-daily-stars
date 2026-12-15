#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitHub 中文项目「总收藏量」排名（Top 100），每周更新一次。

策略：
  1. 按星数区间分片完整覆盖 >= 10000 星的项目（GitHub 搜索单次上限 1000 条，
     因此每片控制在 1000 以内并翻页取全）；另外按 13 种语言各抓前 100 作补充
  2. 中文判定与 fetch.py 共用同一入口 chinese_detector.detect_chinese_signal
     （经 readme_store.inspect_repo 调用），本文件不再维护汉字阈值；
     缓存字段语义一致：chinese_source=S/A/B/readme_zh_file，readme_check_status=
     positive/negative/retry_pending，负缓存带 checked_at + retry_after（30 天 TTL）
  3. 只读复用 data/repos.json 里 fetch.py 的中文判定缓存，本任务自己的判定结果
     单独存 data/ranking_cache.json（各写各的文件，并发时不会互相覆盖）
  4. 按总 star 降序取前 100，产出 data/ranking.js

产出：
  data/ranking.json        完整排名快照（含抓取时间）
  data/ranking.js          看板数据 window.GH_RANKING
  data/ranking_cache.json  本任务独占的中文判定缓存（daily 任务只读合并）

仅用 Python 标准库。Token 读取方式与 fetch.py 一致。
"""

import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

from readme_store import save_readmes, inspect_repo
from chinese_detector import (
    CACHE_VERSION,
    cache_decision,
    has_continuous_zh,
    migrate_records,
    normalize_source,
    update_check_record,
)

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("OUTPUT_DIR", str(BASE_DIR / "data")))
REPOS_FILE = DATA_DIR / "repos.json"            # daily 任务独占写入，本脚本只读
RANK_CACHE_FILE = DATA_DIR / "ranking_cache.json"  # 本脚本独占读写的中文判定缓存
RANK_JSON = DATA_DIR / "ranking.json"
RANK_JS = DATA_DIR / "ranking.js"
RANK_HISTORY = DATA_DIR / "ranking_history.json"
SEARCH_API = "https://api.github.com/search/repositories"
TOP_N = int(os.environ.get("RANKING_TOP_N", "100"))
CST = timezone(timedelta(hours=8))

# 搜索接口独立限流：GitHub 官方认证 30 次/分钟，这里留余量按 25 次/分钟。
# 用滑动窗口精确控制，线程安全（search 由 4 个并发线程共同发出）。
SEARCH_RATE = int(os.environ.get("SEARCH_RATE_LIMIT", "25"))
SEARCH_WINDOW_SEC = 60.0
_search_times = deque()
_search_lock = threading.Lock()


def throttle_search():
    """滑动窗口限流：任意 60 秒窗口内最多 SEARCH_RATE 次搜索请求。"""
    while True:
        with _search_lock:
            now = time.monotonic()
            while _search_times and now - _search_times[0] >= SEARCH_WINDOW_SEC:
                _search_times.popleft()
            if len(_search_times) < SEARCH_RATE:
                _search_times.append(now)
                return
            wait = SEARCH_WINDOW_SEC - (now - _search_times[0]) + 0.05
        time.sleep(max(wait, 0.05))

# 与 fetch.py 保持一致的语言批次和中文判定
LANGUAGES = ["python", "javascript", "typescript", "java", "go", "rust",
             "c++", "c#", "php", "shell", "kotlin", "ruby", "scala"]
# 星数分片：每片总量 < 1000（GitHub Search API 单片最多返回 1000 条），
# 覆盖全部 >= 10000 星项目，避免「每查询只取前 100」漏掉中段高星项目。
STAR_SHARDS = [
    "stars:>=100000", "stars:50000..100000", "stars:40000..50000",
    "stars:30000..40000", "stars:25000..30000", "stars:20000..25000",
    "stars:17500..20000", "stars:15000..17500", "stars:12500..15000",
    "stars:11250..12500", "stars:10000..11250",
]
TOKEN = (os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN") or "").strip()
if not TOKEN:
    for _name in ("github_token.txt", "token.txt"):
        _p = BASE_DIR / _name
        if _p.exists():
            try:
                TOKEN = _p.read_text(encoding="utf-8").strip()
                if TOKEN:
                    break
            except PermissionError:
                continue


def log(msg):
    print(f"[rank {datetime.now(CST).strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def num_stars(x):
    return x if isinstance(x, (int, float)) else 0


def api_get(url, accept="application/vnd.github+json", retries=2):
    headers = {
        "User-Agent": "github-cn-ranking/1.0",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=25) as resp:
                content = resp.read()
                # README 接口用 raw Accept，返回纯文本，不能按 JSON 解析
                if accept == "application/vnd.github.raw":
                    return content.decode("utf-8", errors="replace"), dict(resp.headers)
                return json.loads(content), dict(resp.headers)
        except urllib.error.HTTPError as e:
            if e.code in (403, 429):
                reset = e.headers.get("X-RateLimit-Reset")
                if reset:
                    try:
                        wait = max(0, int(reset) - int(time.time()))
                        if 0 < wait < 120:
                            log(f"API 限流，等待 {wait} 秒")
                            time.sleep(wait + 2)
                            continue
                    except ValueError:
                        pass
            log(f"API HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:120]}")
            return None, dict(e.headers)
        except Exception as e:
            if attempt < retries:
                time.sleep(2)
                continue
            log(f"API 失败: {e}")
            return None, {}
    return None, {}


def gh_search(query, page=1, per_page=100):
    throttle_search()
    params = urllib.parse.urlencode({
        "q": query, "sort": "stars", "order": "desc",
        "per_page": per_page, "page": page,
    })
    data, _ = api_get(f"{SEARCH_API}?{params}")
    return data.get("items", []) if isinstance(data, dict) else []


def collect_candidates():
    """星数分片全量覆盖 + 语言榜补充，合并去重。"""
    seen = set()
    results = []

    def merge(items, label):
        added = 0
        for item in items or []:
            name = item.get("full_name")
            if name and name not in seen:
                seen.add(name)
                results.append(item)
                added += 1
        log(f"批次完成 {label}: 返回 {len(items or [])} 条，新增 {added}")

    def fetch_shard(query):
        """每个分片翻页取全，最多 10 页（1000 条），不足 100 条即结束。"""
        out = []
        for page in range(1, 11):
            items = gh_search(query, page=page)
            if not items:
                break
            out.extend(items)
            if len(items) < 100:
                break
        return out

    single_queries = [f"stars:>=2000 language:{lang}" for lang in LANGUAGES]
    single_queries += ["stars:>=3000 pushed:>=2026-06-01"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {}
        for q in single_queries:
            futures[pool.submit(gh_search, q)] = ("single", q)
        for q in STAR_SHARDS:
            futures[pool.submit(fetch_shard, q)] = ("shard", q)
        for future in as_completed(futures):
            kind, q = futures[future]
            try:
                items = future.result()
            except Exception as e:
                log(f"批次失败 {q}: {e}")
                items = []
            merge(items, q)
    return results


def load_json(path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            log(f"读取 {path.name} 失败: {e}")
    return default


# 写入 ranking_cache.json 时只保留判定结果本身（来源等级、检测状态、时间戳、正文语言），
# 不复制 stars / description 等展示字段：一是避免与 repos.json 各存一份互相过期，
# 二是让周榜缓存文件保持很小（几百条判定仅几十 KB，每天 daily 任务都要读它）
CACHE_FIELDS = ("name", "chinese_source", "readme_check_status", "checked_at",
                "retry_after", "readme_lang")


def simplify(item, source):
    return {
        "name": item.get("full_name", ""),
        "url": item.get("html_url", ""),
        "description": item.get("description") or "",
        "stars": item.get("stargazers_count", 0),
        "forks": item.get("forks_count", 0),
        "language": item.get("language") or "",
        "topics": item.get("topics", [])[:5],
        "chinese_source": source,
        "owner": (item.get("owner") or {}).get("login", ""),
        "created_at": item.get("created_at", ""),
    }


def main():
    if not TOKEN:
        log("错误：未找到 GitHub Token")
        sys.exit(1)

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    now = datetime.now(CST)
    now_str = now.strftime("%Y-%m-%d %H:%M:%S")
    log(f"开始抓取中文项目总收藏榜（Top {TOP_N}）")

    # 幂等闸门：同一 ISO 周已更新过榜单就跳过（配合周二兜底 cron，
    # 周榜被延迟/丢弃时由备选触发补上；正常时第二次触发空跑结束）。
    force = os.environ.get("FORCE", "").strip() in ("1", "true", "True")
    prev_payload = load_json(RANK_JSON, {})
    prev_updated = prev_payload.get("updated_at", "") if isinstance(prev_payload, dict) else ""
    if not force and prev_updated:
        try:
            prev_dt = datetime.strptime(prev_updated, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
            if (prev_dt.isocalendar()[:2] == now.isocalendar()[:2]
                    and timedelta(0) <= now - prev_dt < timedelta(days=6)):
                log(f"本周榜单已在 {prev_updated} 更新过，跳过本次运行（强制重跑请设 FORCE=1）")
                return
        except Exception:
            pass

    candidates = collect_candidates()
    if not candidates:
        log("未获取到候选项目")
        sys.exit(1)
    log(f"候选池 {len(candidates)} 个（去重后）")

    # 中文判定缓存：只读合并 fetch.py 的 repos.json，读写本任务独占的 ranking_cache.json。
    # 两个任务各写各的文件，避免同时起跑时整份重写 repos.json 互相覆盖（rebase 冲突源头）。
    state = load_json(REPOS_FILE, {"updated_at": "", "repos": {}})
    own_state = load_json(RANK_CACHE_FILE, {"updated_at": "", "repos": {}})
    if not isinstance(own_state, dict):
        own_state = {"updated_at": "", "repos": {}}
    own_cache = own_state.setdefault("repos", {})
    if not isinstance(own_cache, dict):
        own_cache = {}
        own_state["repos"] = own_cache

    # ranking_cache 自己的字段也迁到 v3（旧负缓存失效重查，旧正缓存来源归一为 A/B）
    if own_state.get("readme_cache_version") != CACHE_VERSION:
        pos_n, neg_n = migrate_records(own_cache)
        own_state["readme_cache_version"] = CACHE_VERSION
        log(f"ranking 缓存迁移到 v{CACHE_VERSION}：正缓存归一 {pos_n} 条，旧负缓存清除重查 {neg_n} 条")

    cache = {}
    daily = state.get("repos") if isinstance(state.get("repos"), dict) else {}
    # 日榜 repos.json 若还是旧版本（!= 3），其中「无 chinese_source 的负缓存」不可信，直接忽略重查
    trusted_daily = state.get("readme_cache_version") == CACHE_VERSION
    for name, rec in daily.items():
        if not isinstance(rec, dict):
            continue
        if not trusted_daily and not normalize_source(rec.get("chinese_source")):
            continue
        cache[name] = dict(rec)
    for name, rec in own_cache.items():
        if isinstance(rec, dict):
            cache.setdefault(name, {}).update(rec)
    touched = set()

    now_dt = datetime.now(CST)
    det_stats = {"S": 0, "A": 0, "B": 0, "C_primary": 0,
                 "negative": 0, "retry_pending": 0, "ja_ko": 0, "degraded": 0}
    found = []          # (item, source)
    need_detect = []
    for item in candidates:
        name = item.get("full_name")
        if not name:
            continue
        cached = cache.get(name)
        kind, src = cache_decision(cached, now_dt)
        if kind == "positive":
            found.append((item, src))      # 正缓存直接复用，不计入本轮统计
            continue
        # description 每轮免费新数据：A 级命中直接入选，不被旧负缓存阻挡
        if has_continuous_zh(item.get("description") or ""):
            found.append((item, "A"))
            det_stats["A"] += 1
            continue
        if kind == "negative":
            continue                       # 负缓存仍在 TTL 内
        need_detect.append(item)

    log(f"缓存命中中文 {len(found)} 个；待检测 {len(need_detect)} 个")

    # 待检测名额：优先缺失 / retry_pending / 负缓存过期（cache_decision=priority），
    # 按星数降序取前 60（只查高星项目，控制 API 用量）
    need_detect.sort(key=lambda r: -(r.get("stargazers_count") or 0))
    to_check = need_detect[:60]
    log(f"待检测 README {len(need_detect)} 个，本轮检测 {len(to_check)} 个")

    def _inspect(item):
        name = item.get("full_name")
        detail = inspect_repo(name, item.get("description") or "", TOKEN,
                              item.get("default_branch") or "")
        return (name, detail, item)

    if to_check:
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(_inspect, it) for it in to_check]
            for future in as_completed(futures):
                try:
                    name, detail, item = future.result()
                except Exception as e:
                    log(f"中文检测异常（不写负缓存，留待下次）: {e}")
                    continue
                res = detail["result"]
                source = detail["source"]
                rec = cache.setdefault(name, {})
                rec["name"] = name
                touched.add(name)
                status = res.get("status")
                if status == "positive":
                    update_check_record(rec, "positive", source, now_dt)
                    found.append((item, source))
                    lvl = res.get("signal_level") or source
                    if lvl in ("S", "A", "B"):
                        det_stats[lvl] += 1
                elif status == "negative":
                    update_check_record(rec, "negative", None, now_dt)
                    det_stats["negative"] += 1
                else:
                    update_check_record(rec, "retry_pending", None, now_dt)
                    det_stats["retry_pending"] += 1
                if res.get("is_zh_primary"):
                    det_stats["C_primary"] += 1
                if res.get("language_guess") in ("ja", "ko"):
                    det_stats["ja_ko"] += 1
                if res.get("degraded"):
                    det_stats["degraded"] += 1
        log(f"README 检测完成：{len(touched)}/{len(to_check)} 成功")

    # 按总 star 降序取前 N
    ranked = []
    seen_names = set()
    for item, source in found:
        name = item.get("full_name")
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        rec = simplify(item, source)
        cached = cache.setdefault(name, {})
        prev_lang = cached.get("readme_lang")
        cached.update(rec)
        cached["chinese_source"] = source
        if cached.get("readme_check_status") != "positive":
            update_check_record(cached, "positive", source, now_dt)
        if prev_lang:
            rec["readme_lang"] = prev_lang
            cached["readme_lang"] = prev_lang
        touched.add(name)
        ranked.append(rec)

    ranked.sort(key=lambda r: r.get("stars", 0), reverse=True)
    top = ranked[:TOP_N]
    for i, r in enumerate(top, 1):
        r["rank"] = i

    # 每周 star 历史：用于详情页曲线图（榜单项目往往没出现在每日涨星里）
    history = load_json(RANK_HISTORY, {})
    week = datetime.now(CST).strftime("%Y-%m-%d")
    for r in top:
        rec = history.setdefault(r["name"], [])
        if not rec or rec[-1].get("date") != week:
            rec.append({"date": week, "stars": num_stars(r.get("stars"))})
        history[r["name"]] = rec[-60:]
    RANK_HISTORY.write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")

    # 缓存 Top100 的 README（已缓存的自动跳过）；回写正文语言标记（zh/en）供前端标注
    readme_stats = save_readmes([r["name"] for r in top], DATA_DIR, TOKEN)
    langs = readme_stats.get("langs") or {}
    for r in top:
        lang = langs.get(r["name"])
        if not lang:
            cached_rec = cache.get(r["name"]) or {}
            lang = cached_rec.get("readme_lang")
        if lang:
            r["readme_lang"] = lang
            rec = cache.get(r["name"])
            if rec is not None:
                rec["readme_lang"] = lang
                touched.add(r["name"])

    # 上周排名对比（用于「新上榜」标记）
    prev = load_json(RANK_JSON, {})
    prev_names = {r.get("name") for r in prev.get("repos", [])}
    for r in top:
        r["is_new"] = bool(prev_names) and r["name"] not in prev_names

    payload = {
        "updated_at": now_str,
        "top_n": TOP_N,
        "candidates": len(candidates),
        "chinese_found": len(ranked),
        "repos": top,
        "history": {r["name"]: history.get(r["name"], []) for r in top},
    }
    RANK_JSON.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    RANK_JS.write_text(
        "window.GH_RANKING = " + json.dumps(payload, ensure_ascii=False) + ";\n",
        encoding="utf-8",
    )

    # 只回写本任务独占的中文判定缓存；repos.json 归 daily 任务写，这里不碰
    for name in touched:
        src = cache.get(name) or {}
        own_cache[name] = {k: src[k] for k in CACHE_FIELDS if k in src}
    own_state["updated_at"] = now_str
    RANK_CACHE_FILE.write_text(json.dumps(own_state, ensure_ascii=False, indent=2), encoding="utf-8")

    log("中文判定统计: S=%d A=%d B=%d C_primary=%d negative=%d retry_pending=%d ja_ko=%d degraded=%d" % (
        det_stats["S"], det_stats["A"], det_stats["B"], det_stats["C_primary"],
        det_stats["negative"], det_stats["retry_pending"], det_stats["ja_ko"], det_stats["degraded"]))
    log(f"完成：候选 {len(candidates)} → 中文 {len(ranked)} → 取前 {len(top)}")
    print(json.dumps({
        "updated_at": now_str,
        "candidates": len(candidates),
        "chinese_found": len(ranked),
        "top_count": len(top),
        "top5": [f"#{r['rank']} {r['name']} ({r['stars']:,})" for r in top[:5]],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
