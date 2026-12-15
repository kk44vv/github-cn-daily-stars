#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitHub 中文「每日新增 star」项目抓取器

判定标准：过去 24 小时新增 star >= DAILY_THRESHOLD（默认 100），且 README 或描述含中文。
日增数据来源（拒绝输出被截断的数字）：
  1. 主力：相邻两天 star 总数快照做差，覆盖全部候选项目（1500+），无分页上限
  2. 补漏：昨日快照里不存在的新项目，用 events 的 WatchEvent 统计；
     若翻满 300 条仍未到截止线则判定为「可能截断」，直接丢弃该数字，
     等次日快照差值补上——绝不把被砍过的半截数据当成真实日增。
  说明：GitHub 自 2026-07 起将 stargazers 列表限制为仅仓库管理员/协作者，
        GraphQL 同样返回空，故无法从官方接口直接拿第三方仓库的 star 时间戳。
产出：
  data/snapshots/YYYY-MM-DD.json  当天所有候选项目的 star 快照（供次日算差值）
  data/daily/YYYY-MM-DD.json      当天达标的中文项目
  data/repos.json                 累积库（本任务独占写入；只读合并 ranking_cache.json 的判定缓存）
  data/data.js                    看板数据

仅使用 Python 标准库。需要 GitHub Token（放在 token.txt 或环境变量 GITHUB_TOKEN）。
"""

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

from readme_store import save_readmes

# ----------------------------- 配置 -----------------------------
DAILY_THRESHOLD = int(os.environ.get("DAILY_STAR_THRESHOLD", "100"))
BASE_DIR = Path(__file__).resolve().parent
# 云端 Actions 里把 OUTPUT_DIR 设为 docs（GitHub Pages 发布目录）；本地默认 data/
DATA_DIR = Path(os.environ.get("OUTPUT_DIR", str(BASE_DIR / "data")))
DAILY_DIR = DATA_DIR / "daily"
SNAPSHOT_DIR = DATA_DIR / "snapshots"
REPOS_FILE = DATA_DIR / "repos.json"
# 周榜任务（ranking.py）独占的中文判定缓存。这里只读合并用于复用判定结果，
# 绝不写回：daily / weekly 各写各的文件，并发时不会再整份互相覆盖 repos.json。
RANK_CACHE_FILE = DATA_DIR / "ranking_cache.json"
DASHBOARD_DATA = DATA_DIR / "data.js"
# 累积库单独输出，首屏不加载，详情打开时才按需请求（约 500KB，占原 data.js 的 85%）
REPOS_DATA = DATA_DIR / "repos.js"
SEARCH_API = "https://api.github.com/search/repositories"

# 描述超长会显著撑大体积（实测最长一条 5.5 万字符），列表只展示两行，统一截断
DESC_MAX = 300
# 只输出前端真正用到的字段，剔除抓取状态类字段（readme_checked 等）
REPO_FIELDS = ("name", "url", "description", "stars", "daily_stars", "language",
               "topics", "forks", "created_at", "chinese_source", "default_branch",
               "daily_history")


def clip_desc(text) -> str:
    s = (text or "").strip()
    return s if len(s) <= DESC_MAX else s[:DESC_MAX - 1] + "…"


def slim_repo(r: dict) -> dict:
    """裁剪成前端所需字段，并截断描述。源文件不动，避免影响抓取时的中文判定。"""
    out = {k: r[k] for k in REPO_FIELDS if k in r}
    out["description"] = clip_desc(r.get("description"))
    return out

# Token：优先环境变量（兼容 GH_PAT / GITHUB_TOKEN），其次同目录 github_token.txt
TOKEN = (os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN") or "").strip()
if not TOKEN:
    for _name in ("github_token.txt", "token.txt"):
        _token_file = BASE_DIR / _name
        if _token_file.exists():
            try:
                TOKEN = _token_file.read_text(encoding="utf-8").strip()
                if TOKEN:
                    break
            except PermissionError:
                continue

# 中文字符（CJK 基本区 + 扩展 A）
CJK_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
CST = timezone(timedelta(hours=8))

# 搜索批次：覆盖活跃项目、新项目、主流语言
LANGUAGES = ["python", "javascript", "typescript", "java", "go", "rust",
             "c++", "c#", "php", "shell", "kotlin", "ruby", "scala"]
# 每批取前 N 条（GitHub 单查询上限 1000，这里控制 API 用量与覆盖率）
SEARCH_PER_PAGE = 100
# events 补漏的并发数与单次项目上限（仅用于快照里没有的新项目）
STAR_FETCH_WORKERS = 6
STAR_FETCH_LIMIT = 150


def log(msg: str) -> None:
    print(f"[{datetime.now(CST).strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def api_get(url: str, accept: str = "application/vnd.github+json",
            retries: int = 2):
    """GitHub API GET，返回 (解析后的数据, 响应头)。失败返回 (None, {})。"""
    headers = {
        "User-Agent": "github-cn-daily-stars/2.0",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"

    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                content = resp.read()
                if not content:
                    return None, dict(resp.headers)
                # README 接口用 raw Accept，返回纯文本，不能按 JSON 解析
                if accept == "application/vnd.github.raw":
                    return content.decode("utf-8", errors="replace"), dict(resp.headers)
                return json.loads(content), dict(resp.headers)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", errors="replace")[:150]
            if e.code in (403, 429):
                reset = e.headers.get("X-RateLimit-Reset")
                if reset:
                    try:
                        log(f"API 限流，约 {max(0, int(reset) - int(time.time()))} 秒后重置")
                    except ValueError:
                        pass
                return None, dict(e.headers)
            log(f"API HTTP {e.code}: {body}")
            return None, dict(e.headers)
        except Exception as e:
            if attempt < retries:
                time.sleep(1)
                continue
            log(f"API 请求失败: {e}")
            return None, {}
    return None, {}


def gh_search(query: str, per_page: int = SEARCH_PER_PAGE) -> list:
    params = urllib.parse.urlencode({
        "q": query, "sort": "stars", "order": "desc", "per_page": per_page,
    })
    data, _ = api_get(f"{SEARCH_API}?{params}")
    return data.get("items", []) if isinstance(data, dict) else []


def text_has_chinese(text: str, min_count: int = 3) -> bool:
    return len(CJK_RE.findall(text or "")) >= min_count


def readme_has_chinese(full_name: str) -> tuple:
    text, _ = api_get(
        f"https://api.github.com/repos/{full_name}/readme",
        accept="application/vnd.github.raw",
    )
    if not isinstance(text, str):
        return (full_name, False)
    return (full_name, text_has_chinese(text[:12000], min_count=8))


def count_stars_since(full_name: str, since_utc: datetime) -> tuple:
    """
    用 events 的 WatchEvent 统计指定时间点之后新增的 star，返回 (项目名, 新增数, 是否完整)。
    events 硬上限 300 条（实测第 4 页返回 422），因此必须做完整性检测：
    翻满 3 页仍没遇到早于截止时间的事件 → 标记不完整，调用方丢弃该数字，
    等次日快照差值补上，绝不输出被截断的误导性结果。
    """
    cut = since_utc.isoformat().replace("+00:00", "Z")
    count = 0
    for page in range(1, 4):
        items, _ = api_get(
            f"https://api.github.com/repos/{full_name}/events?per_page=100&page={page}"
        )
        if not isinstance(items, list) or not items:
            return (full_name, count, True)  # 数据提前取完，结果完整
        for event in items:
            ts = event.get("created_at", "")
            if ts < cut:
                return (full_name, count, True)  # 已越过截止时间，结果完整
            if event.get("type") == "WatchEvent":
                count += 1
    return (full_name, count, False)  # 翻满 300 条仍未到截止线，可能截断


def collect_candidates() -> list:
    """并发抓取候选池，覆盖活跃项目与新项目。"""
    now = datetime.now(timezone.utc)
    since7 = (now - timedelta(days=7)).strftime("%Y-%m-%d")
    since30 = (now - timedelta(days=30)).strftime("%Y-%m-%d")

    queries = [
        f"stars:>=500 pushed:>={since7}",
        f"stars:>=100 created:>={since30}",
        f"stars:100..500 pushed:>={since7}",
    ]
    queries += [f"stars:>=300 language:{lang}" for lang in LANGUAGES]

    seen = set()
    results = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(gh_search, q): q for q in queries}
        for future in as_completed(futures):
            query = futures[future]
            try:
                items = future.result()
            except Exception as e:
                log(f"批次失败 {query}: {e}")
                items = []
            log(f"批次完成 {query}: {len(items)} 条")
            for item in items:
                name = item.get("full_name")
                if name and name not in seen:
                    seen.add(name)
                    results.append(item)
    return results


def load_json(path: Path, default):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            log(f"读取 {path.name} 失败: {e}")
    return default


def simplify(item: dict, chinese_source: str, daily_stars: int) -> dict:
    return {
        "name": item.get("full_name", ""),
        "url": item.get("html_url", ""),
        "description": item.get("description") or "",
        "stars": item.get("stargazers_count", 0),
        "daily_stars": daily_stars,
        "forks": item.get("forks_count", 0),
        "language": item.get("language") or "",
        "topics": item.get("topics", [])[:5],
        "chinese_source": chinese_source,
        "created_at": item.get("created_at", ""),
        "default_branch": item.get("default_branch", ""),
    }


def main() -> None:
    if not TOKEN:
        log("错误：未找到 GitHub Token。请把 token 写入 token.txt 或设置 GITHUB_TOKEN 环境变量")
        sys.exit(1)

    today = datetime.now(CST).strftime("%Y-%m-%d")
    yesterday = (datetime.now(CST) - timedelta(days=1)).strftime("%Y-%m-%d")
    log(f"开始抓取（{today}，日增门槛 >= {DAILY_THRESHOLD}）")

    # 幂等闸门：同一天已经产出过日榜与快照就直接退出（配合「双 cron 兜底」，
    # 第二次触发空跑结束；也避免延迟补跑/手动重复触发把当天数据反复覆盖）。
    force = os.environ.get("FORCE", "").strip() in ("1", "true", "True")
    today_daily = DAILY_DIR / f"{today}.json"
    today_snap_file = SNAPSHOT_DIR / f"{today}.json"
    if not force and today_daily.exists() and today_snap_file.exists():
        log(f"{today} 的日榜与快照已存在，跳过本次运行（强制重抓请设 FORCE=1）")
        return

    for d in (DAILY_DIR, SNAPSHOT_DIR):
        d.mkdir(parents=True, exist_ok=True)

    candidates = collect_candidates()
    if not candidates:
        log("未获取到候选项目，可能是网络或 API 问题")
        sys.exit(1)
    log(f"候选项目 {len(candidates)} 个")

    # 当天快照
    today_snap = {
        i["full_name"]: i.get("stargazers_count", 0)
        for i in candidates if i.get("full_name")
    }
    captured_at = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    (SNAPSHOT_DIR / f"{today}.json").write_text(
        json.dumps({"date": today, "captured_at": captured_at, "stars": today_snap},
                   ensure_ascii=False), encoding="utf-8"
    )

    # 日增计算主路径：快照差值，覆盖全部候选项目，无分页截断
    daily_map = {}
    prev_stars = {}
    span_days = 1
    # 优先取昨日快照；若昨日缺失（例如前一天任务失败未提交），
    # 回溯最近一份历史快照，并按间隔天数折算成日均，避免整轮退化成 events 补漏。
    for back in range(1, 15):
        base_day = (datetime.now(CST) - timedelta(days=back)).strftime("%Y-%m-%d")
        snap = load_json(SNAPSHOT_DIR / f"{base_day}.json", {})
        if isinstance(snap, dict) and snap.get("stars"):
            prev_stars = snap["stars"]
            span_days = back
            break

    # 固定用「基期 00:30 北京时间」为统计起点，与每天 00:30 的定时对齐。
    # 不能沿用快照的 captured_at：改时间后的过渡期快照可能是晚上抓的，
    # 会导致窗口只有几小时、差值几乎全为 0。
    since_utc = (datetime.now(CST) - timedelta(days=span_days)) \
        .replace(hour=0, minute=30, second=0, microsecond=0).astimezone(timezone.utc)

    if prev_stars:
        for name, stars in today_snap.items():
            if name in prev_stars:
                diff = max(0, stars - prev_stars[name])
                daily_map[name] = int(round(diff / span_days)) if span_days > 1 else diff
        if span_days > 1:
            log(f"近 {span_days} 天无快照，改以 {base_day} 为基线并按日均折算；覆盖 {len(daily_map)} 个项目")
            method = f"{span_days} 日快照差值（日均）+ events 补漏"
        else:
            log(f"快照差值算日增（起点 00:30），覆盖 {len(daily_map)} 个项目（无分页上限）")
            method = "24h 快照差值 + events 补漏"
    else:
        method = "events 补漏（首次运行）"
        log("无历史快照，改用 events 统计（截断项目会被丢弃，次日快照补上）")

    # 补漏路径：昨日快照里不存在的项目（新上榜项目），用 events 统计
    missing = [i for i in candidates
               if i.get("full_name") and i["full_name"] not in daily_map
               and i.get("stargazers_count", 0) <= 50000]
    missing.sort(key=lambda r: (
        0 if text_has_chinese(r.get("description") or "") else 1,
        -r.get("stargazers_count", 0),
    ))
    to_fetch = missing[:STAR_FETCH_LIMIT]
    if to_fetch:
        log(f"events 补漏 {len(to_fetch)} 个新项目（截断项目将丢弃）")
        fetched = 0
        truncated = 0
        with ThreadPoolExecutor(max_workers=STAR_FETCH_WORKERS) as pool:
            futures = [pool.submit(count_stars_since, i["full_name"], since_utc) for i in to_fetch]
            for future in as_completed(futures):
                try:
                    name, delta, complete = future.result()
                    if complete:
                        fetched += 1
                        daily_map[name] = max(0, delta)
                    else:
                        truncated += 1
                except Exception:
                    continue
        log(f"events 补漏成功 {fetched}/{len(to_fetch)}；因可能截断丢弃 {truncated} 个（次日快照补上）")

    qualified = {name: delta for name, delta in daily_map.items() if delta >= DAILY_THRESHOLD}
    log(f"日增 >= {DAILY_THRESHOLD} 的项目 {len(qualified)} 个")

    # 中文识别：只对达标项目执行
    by_name = {i.get("full_name"): i for i in candidates if i.get("full_name")}
    state = load_json(REPOS_FILE, {"updated_at": "", "repos": {}})
    repos = state.setdefault("repos", {})
    # 只读叠加周榜的判定缓存（ranking.py 独占写 ranking_cache.json），
    # 让两个任务共享中文判定结果而不用同时改写同一个文件
    rank_cache = load_json(RANK_CACHE_FILE, {})
    rank_cache = rank_cache.get("repos") if isinstance(rank_cache, dict) else None
    if not isinstance(rank_cache, dict):
        rank_cache = {}

    # 一次性迁移：此前 README 接口被误当 JSON 解析而失败，
    # 失败结果被写成「已检测、非中文」缓存，导致这些项目永久被跳过。
    if state.get("readme_cache_version") != 2:
        cleared = 0
        for rec in repos.values():
            if isinstance(rec, dict) and rec.get("readme_checked") and not rec.get("chinese_source"):
                rec.pop("readme_checked", None)
                cleared += 1
        state["readme_cache_version"] = 2
        log(f"清理历史误标记的 README 缓存 {cleared} 条")

    found = []
    need_readme = []
    for name, delta in qualified.items():
        item = by_name.get(name)
        if not item:
            continue
        desc = item.get("description") or ""
        existing = repos.get(name)
        if not (isinstance(existing, dict) and existing.get("chinese_source")):
            alt = rank_cache.get(name)
            if isinstance(alt, dict):
                existing = alt
        if text_has_chinese(desc):
            found.append((item, "description", delta))
        elif existing and existing.get("chinese_source"):
            found.append((item, existing["chinese_source"], delta))
        elif existing and existing.get("readme_checked"):
            continue
        else:
            need_readme.append(item)

    need_readme.sort(key=lambda r: r.get("stargazers_count", 0), reverse=True)
    to_check_readme = need_readme[:120]
    log(f"description 命中 {len(found)} 个；待检测 README {len(to_check_readme)} 个")
    checked = set()
    if to_check_readme:
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(readme_has_chinese, i["full_name"]) for i in to_check_readme]
            for future in as_completed(futures):
                try:
                    name, is_cn = future.result()
                except Exception:
                    continue
                checked.add(name)
                if is_cn:
                    item = next((i for i in to_check_readme if i.get("full_name") == name), None)
                    if item:
                        found.append((item, "readme", qualified[name]))

    for item in to_check_readme:
        name = item.get("full_name")
        if name in checked and not any(f[0].get("full_name") == name for f in found):
            rec = repos.setdefault(name, {})
            rec.setdefault("name", name)
            rec["readme_checked"] = True

    final_found = []
    for item, source, delta in found:
        info = simplify(item, source, delta)
        rec = repos.setdefault(info["name"], {})
        rec.update(info)
        rec["readme_checked"] = True
        rec.setdefault("first_seen", today)
        rec["last_seen"] = today
        history = rec.setdefault("daily_history", [])
        if not history or history[-1].get("date") != today:
            history.append({"date": today, "daily_stars": delta, "stars": info["stars"]})
        final_found.append(info)

    final_found.sort(key=lambda r: r["daily_stars"], reverse=True)

    # 同日重跑保护：若本次结果为空但已有同日非空快照，保留原结果（避免抽样波动把结果冲掉）
    today_file = DAILY_DIR / f"{today}.json"
    if not final_found and today_file.exists():
        try:
            prev_day = json.loads(today_file.read_text(encoding="utf-8"))
            if prev_day.get("repos"):
                log(f"本次未抓到达标中文项目，保留同日已有结果（{len(prev_day['repos'])} 个）")
                final_found = prev_day["repos"]
                qualified = {r["name"]: r.get("daily_stars", 0) for r in final_found}
        except Exception:
            pass

    snapshot = {
        "date": today,
        "captured_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
        "candidates": len(candidates),
        "qualified": len(qualified),
        "method": method,
        "threshold": DAILY_THRESHOLD,
        "repos": final_found,
    }
    (DAILY_DIR / f"{today}.json").write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    state["updated_at"] = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    state["threshold"] = DAILY_THRESHOLD
    REPOS_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    # 增量缓存 README：今日达标项目 + 尚未缓存的高星项目（每轮限量，逐步补全）
    all_repos = [r for r in repos.values() if r.get("chinese_source")]
    readme_targets = [r["name"] for r in final_found if r.get("name")]
    readme_targets += [r["name"] for r in sorted(all_repos,
                       key=lambda x: x.get("stars", 0), reverse=True)
                       if r.get("name")][:60]
    save_readmes(readme_targets, DATA_DIR, TOKEN)

    all_repos = [r for r in repos.values() if r.get("chinese_source")]
    all_repos.sort(key=lambda r: r.get("daily_stars", 0), reverse=True)
    daily_list = []
    for p in sorted(DAILY_DIR.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            daily_list.append({
                "date": d["date"],
                "captured_at": d.get("captured_at", ""),
                "candidates": d.get("candidates", 0),
                "qualified": d.get("qualified", 0),
                "count": len(d.get("repos", [])),
                "method": d.get("method", ""),
                "repos": d.get("repos", []),
            })
        except Exception:
            continue

    # 首屏数据：只含每日列表与元信息，不再带累积库
    payload = {
        "generated_at": state["updated_at"],
        "threshold": DAILY_THRESHOLD,
        "daily": [dict(day, repos=[slim_repo(r) for r in day.get("repos", [])])
                  for day in daily_list],
    }
    DASHBOARD_DATA.write_text(
        "window.GH_CN_DATA = " + json.dumps(payload, ensure_ascii=False) + ";\n",
        encoding="utf-8",
    )
    # 累积库：供详情页趋势图按需加载
    repos_payload = {
        "generated_at": state["updated_at"],
        "repos": [slim_repo(r) for r in all_repos],
    }
    REPOS_DATA.write_text(
        "window.GH_CN_REPOS = " + json.dumps(repos_payload, ensure_ascii=False) + ";\n",
        encoding="utf-8",
    )

    log(f"完成：候选 {len(candidates)} → 日增达标 {len(qualified)} → 中文 {len(final_found)}；累计 {len(all_repos)}")
    print(json.dumps({
        "date": today,
        "threshold": DAILY_THRESHOLD,
        "method": method,
        "candidates": len(candidates),
        "qualified": len(qualified),
        "chinese_repos": len(final_found),
        "total_in_library": len(all_repos),
        "top5": [f"{r['name']} (+{r['daily_stars']})" for r in final_found[:5]],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
