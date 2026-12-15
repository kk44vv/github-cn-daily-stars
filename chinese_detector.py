#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
统一中文检测模块（chinese_detector）。

所有「项目是否含中文」「默认 README 能否直接作为中文正文展示」的判定都在这里完成，
fetch.py / ranking.py / readme_store.py 不再各自维护汉字阈值。

分层设计：
  S 级（免检）：仓库里存在明确的中文文档文件（README.zh.md / README.zh-CN.md /
                docs/zh/README.md / 路径含 /zh/、-CN、_CN、.zh. 的 Markdown 等）。
  A 级（入选）：description 原文存在连续 >= CONTINUOUS_ZH_MIN 个汉字。
  B 级（入选）：README 去噪后存在连续 >= CONTINUOUS_ZH_MIN 个汉字。
  C 级（展示）：去噪后 汉字 / (汉字+假名+谚文+拉丁字母) >= ZH_PRIMARY_RATIO，
                仅决定默认 README 能否直接当中文正文用，不单独决定入选。

语言区分：
  优先使用调用方注入的 lang_classifier（或可选的 cjclassifier）；
  否则退化为假名/谚文占比启发式（degraded=True），
  假名+谚文 / (汉字+假名+谚文) > JA_KO_RATIO_THRESHOLD 判为 ja / ko，
  此时 has_chinese=False 且 status='retry_pending'，绝不写永久负缓存。

负缓存语义：
  status='negative' 仅当 README 完整拉取、clean_text 非空、S/A/B 均未命中、
  且语言不是 ja/ko 时才成立；负缓存带 checked_at 与 retry_after（TTL 30 天），
  过期后重新检测。
"""

import re
from datetime import datetime, timedelta, timezone

# ----------------------------- 配置常量 -----------------------------
CJK_BASIC = (0x4E00, 0x9FFF)
CJK_EXT_A = (0x3400, 0x4DBF)
CONTINUOUS_ZH_MIN = 4
ZH_PRIMARY_RATIO = 0.15
JA_KO_RATIO_THRESHOLD = 0.20
NEGATIVE_TTL_DAYS = 30
README_MAX_SCAN_CHARS = 50000  # 超过则头尾各取 25000
CACHE_VERSION = 3

CST = timezone(timedelta(hours=8))

# ----------------------------- 字符分类 -----------------------------
_HAN_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_KANA_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9d]")
_HANGUL_RE = re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]")
_LATIN_RE = re.compile(r"[A-Za-z]")
CONTINUOUS_ZH_RE = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]{%d,}" % CONTINUOUS_ZH_MIN)

# ----------------------------- S 级中文文档路径 -----------------------------
# 文件名：README.zh.md / README.zh-CN.md / README_CN.md / README_ZH.md 等
_ZH_DOC_NAME_RE = re.compile(
    r"^readme[._-](zh|zh[._-]?cn|cn|zh[._-]?hans|chinese|中文)([._-][^/]*)?\.(md|markdown)$",
    re.I,
)
_ZH_DIR_SEGMENTS = ("/zh/", "/zh-cn/", "/zh_cn/", "/zh-hans/", "/chinese/")
_TRAD_DOC_RE = re.compile(r"(zh[._-]?(tw|hk|hant)|繁體|繁体)", re.I)


def is_zh_doc_path(path: str) -> bool:
    """路径是否为明确的中文文档文件（S 级判定用）。"""
    if not path or not isinstance(path, str):
        return False
    p = path.replace("\\", "/").strip().lstrip("./")
    if not p:
        return False
    low = p.lower()
    if not (low.endswith(".md") or low.endswith(".markdown")):
        return False
    base = low.rsplit("/", 1)[-1]
    if _ZH_DOC_NAME_RE.match(base) or base == "中文readme.md":
        return True
    if any(seg in low for seg in _ZH_DIR_SEGMENTS):
        return True
    # 路径含 -CN / _CN / .zh. 的 Markdown 文件（按原文大小写匹配 -CN/_CN）
    if "-CN" in p or "_CN" in p or ".zh." in low:
        return True
    return False


def is_trad_doc_path(path: str) -> bool:
    """中文文档路径是否偏繁体（用于简体优先排序）。"""
    return bool(_TRAD_DOC_RE.search(path or ""))


# ----------------------------- 文本去噪 -----------------------------
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?(?:```|$)|~~~[\s\S]*?(?:~~~|$)")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_HTML_BLOCK_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)|!\[[^\]]*\]\[[^\]]*\]")
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\([^)]*\)|\[[^\]]*\]\[[^\]]*\]")
_REF_DEF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*\S+.*$", re.M)
_URL_RE = re.compile(r"(?:https?|ftp)://[^\s)\]>\"']+|www\.[^\s)\]>\"']+", re.I)
_TABLE_LINE_RE = re.compile(r"^\s*\|.*\|\s*$", re.M)
_VERSION_RE = re.compile(r"(?<![\w.])v?\d+(?:\.\d+){1,3}(?:[-+][0-9A-Za-z][0-9A-Za-z.-]*)?(?![\w.])")
_MD_MARKER_RE = re.compile(r"[*_`#>\[\]()~|!]+")
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U0001F1E6-\U0001F1FF\U00002600-\U000027BF"
    "\U00002B00-\U00002BFF\uFE0F\u200D\u20E3]"
)
# snake_case / kebab-case / camelCase 长标识符
_IDENT_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9]*(?:[_-][A-Za-z0-9]+)+"
    r"|[a-z][a-z0-9]*(?:[A-Z][A-Za-z0-9]*)+"
)
_LONG_IDENT_LEN = 10


def _limit_scan(text: str) -> str:
    if len(text) <= README_MAX_SCAN_CHARS:
        return text
    half = README_MAX_SCAN_CHARS // 2
    return text[:half] + "\n" + text[-half:]


def clean_for_detect(text: str) -> str:
    """检测前去噪：代码块/行内代码/链接/URL/HTML/表格/版本号/Markdown 标记/emoji/长标识符。"""
    if not text:
        return ""
    s = _limit_scan(text)
    s = _FENCED_CODE_RE.sub(" ", s)
    s = _INLINE_CODE_RE.sub(" ", s)
    s = _HTML_COMMENT_RE.sub(" ", s)
    s = _HTML_BLOCK_RE.sub(" ", s)
    s = _HTML_TAG_RE.sub(" ", s)
    s = _MD_IMAGE_RE.sub(" ", s)
    s = _MD_LINK_RE.sub(" ", s)
    s = _REF_DEF_RE.sub(" ", s)
    s = _URL_RE.sub(" ", s)
    s = _TABLE_LINE_RE.sub("", s)
    s = _VERSION_RE.sub(" ", s)
    s = _IDENT_RE.sub(lambda m: " " if len(m.group(0)) >= _LONG_IDENT_LEN else m.group(0), s)
    s = _EMOJI_RE.sub(" ", s)
    s = _MD_MARKER_RE.sub(" ", s)
    # 压缩空白（保留换行感，便于后续统计）
    s = re.sub(r"[ \t]{2,}", " ", s)
    s = re.sub(r"\n{2,}", "\n", s)
    return s.strip()


# ----------------------------- 语言区分 -----------------------------
def text_stats(text: str) -> dict:
    t = text or ""
    return {
        "han": len(_HAN_RE.findall(t)),
        "kana": len(_KANA_RE.findall(t)),
        "hangul": len(_HANGUL_RE.findall(t)),
        "latin": len(_LATIN_RE.findall(t)),
    }


def _heuristic_language(stats: dict) -> str:
    han, kana, hangul = stats["han"], stats["kana"], stats["hangul"]
    total = han + kana + hangul
    if total == 0:
        return "unknown"
    foreign_ratio = (kana + hangul) / total
    if foreign_ratio > JA_KO_RATIO_THRESHOLD:
        return "ja" if kana >= hangul else "ko"
    return "zh" if han > 0 else "unknown"


def _try_cjclassifier():
    """可选：如果环境里装了 cjclassifier 就用它。当前环境未安装 → 返回 None 走启发式。"""
    try:
        import cjclassifier  # type: ignore
    except Exception:
        return None
    for name in ("classify", "detect", "predict"):
        fn = getattr(cjclassifier, name, None)
        if callable(fn):
            return fn
    return None


def _normalize_lang_label(raw) -> str:
    s = str(raw or "").strip().lower()
    if s.startswith("zh") or s in ("chinese", "cmn", "zho"):
        return "zh"
    if s.startswith("ja") or s in ("japanese", "jpn"):
        return "ja"
    if s.startswith("ko") or s in ("korean", "kor"):
        return "ko"
    return "unknown"


def classify_language(clean_text: str, lang_classifier=None):
    """返回 (language_guess, degraded, stats)。"""
    stats = text_stats(clean_text)
    if lang_classifier is not None:
        try:
            guess = _normalize_lang_label(lang_classifier(clean_text))
            return guess, False, stats
        except Exception:
            pass
    ext = _try_cjclassifier()
    if ext is not None:
        try:
            guess = _normalize_lang_label(ext(clean_text))
            return guess, False, stats
        except Exception:
            pass
    return _heuristic_language(stats), True, stats


def has_continuous_zh(text: str) -> bool:
    """是否含连续 >= CONTINUOUS_ZH_MIN 个汉字。"""
    return bool(CONTINUOUS_ZH_RE.search(text or ""))


def text_is_zh_primary(text: str, lang_classifier=None) -> bool:
    """展示层：默认 README 去噪后是否以中文为主（且不是日/韩文）。"""
    clean = clean_for_detect(text or "")
    if not clean:
        return False
    guess, _degraded, stats = classify_language(clean, lang_classifier)
    if guess in ("ja", "ko"):
        return False
    natural = stats["han"] + stats["kana"] + stats["hangul"] + stats["latin"]
    ratio = stats["han"] / natural if natural else 0.0
    return ratio >= ZH_PRIMARY_RATIO


# ----------------------------- 主检测入口 -----------------------------
def _result(has_chinese, signal_level, is_zh_primary, language_guess,
            degraded, reason, status) -> dict:
    return {
        "has_chinese": bool(has_chinese),
        "signal_level": signal_level,
        "is_zh_primary": bool(is_zh_primary),
        "language_guess": language_guess,
        "degraded": bool(degraded),
        "reason": reason,
        "status": status,
    }


def detect_chinese_signal(
    repo_full_name: str,
    description: str | None,
    readme_text: str | None,
    zh_file_paths: list[str] | None = None,
    *,
    lang_classifier=None,
) -> dict:
    """统一中文检测入口。返回字段见模块文档与执行文档第 2.1 节。"""
    # Step 1 — S 级免检：存在明确中文文档文件
    paths = [p for p in (zh_file_paths or []) if isinstance(p, str)]
    if any(is_zh_doc_path(p) for p in paths):
        return _result(True, "S", True, "unknown", False, "zh_doc_file", "positive")

    # Step 2 — 文本预处理；拉取失败/空文本不写负缓存
    if not isinstance(readme_text, str) or not readme_text.strip():
        return _result(False, None, False, "unknown", False,
                       "readme_empty_or_error", "retry_pending")
    clean = clean_for_detect(readme_text)
    if not clean.strip():
        return _result(False, None, False, "unknown", False,
                       "clean_text_empty", "retry_pending")

    # Step 3 — 语言区分
    guess, degraded, stats = classify_language(clean, lang_classifier)
    if guess in ("ja", "ko"):
        return _result(False, None, False, guess, degraded, "ja/ko_detected",
                       "retry_pending")

    # Step 6（提前算好，保证 A/B 命中时也带上展示层判定）— C 级正文语言占比
    natural = stats["han"] + stats["kana"] + stats["hangul"] + stats["latin"]
    zh_ratio = stats["han"] / natural if natural else 0.0
    is_primary = zh_ratio >= ZH_PRIMARY_RATIO

    # Step 4 — A 级：description 连续中文
    if has_continuous_zh(description or ""):
        return _result(True, "A", is_primary, guess, degraded, "description_zh", "positive")

    # Step 5 — B 级：README 去噪后连续中文
    if has_continuous_zh(clean):
        return _result(True, "B", is_primary, guess, degraded, "readme_zh", "positive")

    # Step 7 — 负缓存决策（能走到这里说明 README 完整、clean 非空、非 ja/ko、S/A/B 未命中）
    return _result(False, None, False, guess, degraded, "no_chinese", "negative")


# ----------------------------- 缓存语义辅助 -----------------------------
_LEGACY_SOURCE_MAP = {"description": "A", "readme": "B"}
VALID_SOURCES = ("S", "A", "B", "readme_zh_file")


def normalize_source(src) -> str | None:
    """把旧版 chinese_source（description/readme）归一为 A/B；其他值原样返回。"""
    if not src or not isinstance(src, str):
        return None
    return _LEGACY_SOURCE_MAP.get(src, src)


def now_cst() -> datetime:
    return datetime.now(CST)


def _to_dt(value) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=CST)
    return now_cst()


def iso(dt: datetime) -> str:
    return dt.astimezone(CST).isoformat(timespec="seconds")


def parse_iso(value):
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=CST)
    except Exception:
        return None


def cache_decision(rec, now_dt=None) -> tuple:
    """根据缓存记录决定处理方式，返回 (kind, source)。

    kind:
      "positive"       已有有效正缓存，直接复用（source 为归一后的来源）
      "negative"       负缓存仍在 TTL 内，本轮跳过
      "priority"       需要（重新）检测：无记录 / retry_pending / 负缓存已过期 / 旧格式
    """
    now = _to_dt(now_dt)
    if not isinstance(rec, dict):
        return ("priority", None)
    src = normalize_source(rec.get("chinese_source"))
    if src:
        return ("positive", src)
    if rec.get("readme_check_status") == "negative":
        ra = parse_iso(rec.get("retry_after"))
        if ra is not None and ra > now:
            return ("negative", None)
        return ("priority", None)
    return ("priority", None)


def update_check_record(rec: dict, status: str, source=None, now_dt=None) -> dict:
    """把一次检测结果写进记录（原地修改并返回）。

    status: "positive" | "negative" | "retry_pending"
    """
    now = _to_dt(now_dt)
    rec.pop("readme_checked", None)
    rec["readme_check_status"] = status
    rec["checked_at"] = iso(now)
    if status == "positive":
        rec["chinese_source"] = normalize_source(source)
        rec["retry_after"] = None
    elif status == "negative":
        rec.pop("chinese_source", None)
        rec["retry_after"] = iso(now + timedelta(days=NEGATIVE_TTL_DAYS))
    else:  # retry_pending：不写负缓存、不写 TTL
        rec.pop("chinese_source", None)
        rec["retry_after"] = None
    return rec


def migrate_records(repos: dict) -> tuple:
    """把 v2 及更早的缓存字典迁移到 v3 语义，返回 (正缓存归一数, 旧负缓存清除数)。

    - 旧正缓存 chinese_source=description/readme → A/B，补 readme_check_status=positive
    - 旧负缓存（readme_checked=true 且无正 source）不可信：清掉字段等待重查
    """
    pos_n = 0
    neg_n = 0
    if not isinstance(repos, dict):
        return (0, 0)
    for rec in repos.values():
        if not isinstance(rec, dict):
            continue
        src = normalize_source(rec.get("chinese_source"))
        if src:
            rec["chinese_source"] = src
            rec["readme_check_status"] = "positive"
            if not rec.get("checked_at"):
                rec["checked_at"] = iso(now_cst())
            rec.pop("retry_after", None)
            rec.pop("readme_checked", None)
            pos_n += 1
        else:
            if rec.get("readme_checked") or rec.get("readme_check_status") == "negative":
                rec.pop("readme_checked", None)
                rec.pop("readme_check_status", None)
                rec.pop("checked_at", None)
                rec.pop("retry_after", None)
                neg_n += 1
    return (pos_n, neg_n)
