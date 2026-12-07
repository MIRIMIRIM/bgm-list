#!/usr/bin/env python3
"""Read-only exporter: reads full anime_list from PostgreSQL and writes Lunet data, compact search index & routes."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db_config import connect_db, load_db_config  # noqa: E402

JST = dt.timezone(dt.timedelta(hours=9))
UTC = dt.timezone.utc

TIME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:\s+(\d{1,2}):(\d{2})(?:[:;](\d{2}))?)?$")
EXCEL_FRAC_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\s+(0\.\d+)(?::00)?$")
SEASON_TEXT_RE = re.compile(r"^(\d{4})\s*([冬春夏秋])$")
FLEX_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
X_HANDLE_RE = re.compile(r"^(?:[@＠])?([A-Za-z0-9_]{3,20})$")
SEASON_DIR_RE = re.compile(r"^\d{4}-(01|04|07|10)$")
YEAR_DIR_RE = re.compile(r"^\d{4}$")

WEEKDAYS_ZH = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
# JS Date.getUTCDay() mapping: Sunday=0, Monday=1 .. Saturday=6
PY_TO_JS_WEEKDAY = {6: 0, 0: 1, 1: 2, 2: 3, 3: 4, 4: 5, 5: 6}

SEASON_NAME_BY_MONTH = {
    "01": "冬季",
    "04": "春季",
    "07": "夏季",
    "10": "秋季",
}
SEASON_TEXT_TO_MONTH = {
    "冬": "01",
    "春": "04",
    "夏": "07",
    "秋": "10",
}

CATEGORY_MAP = {
    "TVA": "TVA",
    "WEB": "WEB",
    "MOV": "MOV",
    "OVA": "OVA",
    "OAD": "OVA",
    "TVSP": "SP",
    "SP": "SP",
}

CATEGORY_LABELS = {
    "TVA": "TV",
    "WEB": "WEB",
    "OVA": "OVA",
    "SP": "特别篇",
    "MOV": "剧场版",
    "OTHER": "其他",
}

SERIES_CATEGORY_ORDER = ["TVA", "WEB", "SP", "OTHER"]
MOVIE_PAGE_CATEGORIES = {"MOV", "OVA"}
MOVIE_CATEGORY_ORDER = ["MOV", "OVA"]
TBA_CATEGORY_ORDER = ["TVA", "MOV", "WEB", "OVA", "SP", "OTHER"]

COUR_TYPE_META: dict[str, tuple[str, str]] = {
    "2cour": ("连续半年", "cour"),
    "split_2cour_1": ("分割半年·上", "split"),
    "split_2cour_2": ("分割半年·下", "split"),
    "3cour": ("连续三季", "cour"),
    "split_3cour_1": ("分割三季·1", "split"),
    "split_3cour_2": ("分割三季·2", "split"),
    "split_3cour_3": ("分割三季·3", "split"),
    "4cour": ("年番", "cour"),
    "long": ("长期播出", "cour"),
}

RELEASE_MODE_META: dict[str, tuple[str, str]] = {
    "binge": ("全集上线", "binge"),
    "batch": ("分批上线", "binge"),
    "daily": ("日更", "binge"),
    "monthly": ("月更", "binge"),
}

WEEKDAY_FILTER_ORDER = [
    ("1", "周一"),
    ("2", "周二"),
    ("3", "周三"),
    ("4", "周四"),
    ("5", "周五"),
    ("6", "周六"),
    ("0", "周日"),
    ("tbd", "待定"),
]


def normalize_text(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned if cleaned else None


def normalize_category(value: str | None) -> str:
    cleaned = normalize_text(value)
    if not cleaned:
        return "OTHER"
    return CATEGORY_MAP.get(cleaned.upper(), "OTHER")


def normalize_url(value: str | None, *, is_x: bool = False, strict: bool = True) -> str | None:
    cleaned = normalize_text(value)
    if not cleaned:
        return None

    # Ignore historical date strings accidentally stored in URL columns (e.g. 2020/7/29)
    if FLEX_DATE_RE.fullmatch(cleaned):
        if strict:
            raise ValueError(f"Invalid URL (date string): {cleaned!r}")
        return None

    if is_x and "://" not in cleaned and "/" not in cleaned:
        m = X_HANDLE_RE.fullmatch(cleaned)
        if m:
            return f"https://x.com/{m.group(1)}"

    if "://" not in cleaned and re.match(r"^[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}(/.*)?$", cleaned):
        cleaned = f"https://{cleaned}"

    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        if strict:
            raise ValueError(f"Invalid URL: {cleaned!r}")
        return None

    if parsed.netloc.lower() in ("x.com", "www.x.com", "twitter.com", "www.twitter.com") and parsed.query:
        cleaned = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"

    return cleaned


def parse_flexible_date(raw: dt.date | dt.datetime | str | None) -> str | None:
    """Parse date/datetime objects or YYYY-MM-DD / YYYY/M/D strings (e.g. anime_list.web / disc_release)."""
    if raw is None:
        return None
    if isinstance(raw, dt.datetime):
        raw = raw.date()
    if isinstance(raw, dt.date):
        return None if raw.year >= 2099 else raw.isoformat()
    cleaned = normalize_text(raw)
    if not cleaned:
        return None
    match = FLEX_DATE_RE.fullmatch(cleaned)
    if not match:
        return None
    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))
    if year >= 2099:
        return None
    try:
        return dt.date(year, month, day).isoformat()
    except ValueError:
        return None


def month_to_season_code(year: int, month: int) -> str:
    """Map calendar (year, month) to disjoint anime season code:
    Dec(Y-1)/Jan(Y)/Feb(Y) -> Y-01; Mar/Apr/May -> Y-04; Jun/Jul/Aug -> Y-07; Sep/Oct/Nov -> Y-10.
    """
    if month == 12:
        return f"{year + 1:04d}-01"
    if month in (1, 2):
        return f"{year:04d}-01"
    if month in (3, 4, 5):
        return f"{year:04d}-04"
    if month in (6, 7, 8):
        return f"{year:04d}-07"
    return f"{year:04d}-10"


def season_code_label(season_code: str) -> str:
    year, mo = season_code.split("-")
    return f"{year} {SEASON_NAME_BY_MONTH[mo]}"


def parse_time_begin(raw: str | None, *, is_movie: bool = False) -> tuple[str | None, str | None]:
    """Parse time_begin into (broadcast_date_jst, broadcast_time_30h).

    Supports standard YYYY-MM-DD [HH:MM[:SS]], semicolon typo HH:MM;SS,
    legacy Excel fractional-day times (e.g. 2021-04-04 0.979166667),
    and season-only strings (e.g. 2021夏).
    """
    cleaned = normalize_text(raw)
    if not cleaned:
        return None, None

    if SEASON_TEXT_RE.fullmatch(cleaned):
        return None, None

    frac_match = EXCEL_FRAC_RE.fullmatch(cleaned)
    if frac_match:
        year, month, day = int(frac_match.group(1)), int(frac_match.group(2)), int(frac_match.group(3))
        total_min = round(float(frac_match.group(4)) * 24 * 60)
        hour, minute = divmod(total_min, 60)
        if not (0 <= hour <= 29 and 0 <= minute <= 59):
            raise ValueError(f"Excel fractional time out of range: {cleaned!r}")
        time_str = f"{hour:02d}:{minute:02d}"
        if year >= 2099:
            return None, time_str
        return dt.date(year, month, day).isoformat(), time_str

    match = TIME_RE.fullmatch(cleaned)
    if not match:
        raise ValueError(f"Unsupported time_begin format: {cleaned!r}")

    year, month, day = int(match.group(1)), int(match.group(2)), int(match.group(3))

    time_str: str | None = None
    if match.group(4) is not None:
        hour, minute = int(match.group(4)), int(match.group(5))
        if not (0 <= hour <= 29 and 0 <= minute <= 59):
            raise ValueError(f"30h time out of range (00:00-29:59): {cleaned!r}")
        time_str = f"{hour:02d}:{minute:02d}"

    if year >= 2099:
        return None, time_str

    try:
        date_obj = dt.date(year, month, day)
    except ValueError:
        if 1 <= month <= 12 and day in (0, 31):
            return None, time_str
        raise ValueError(f"Invalid calendar date in time_begin: {cleaned!r}")

    # Date-only day-31 values (e.g. 2027-01-31, 2026-12-31) mark month/season/year-only TBD.
    if time_str is None and day == 31:
        return None, None

    return date_obj.isoformat(), time_str


def classify_bucket(raw_time_begin: str | None, category: str) -> tuple[str, str] | None:
    """Assign a DB row to ('tba', 'tba'|YYYY) | ('movie', YYYY) | ('season', YYYY-MM) | None.

    MOV and OVA/OAD rows share the yearly movie view; date-only YYYY-12-31 on
    seasonal series rows means 'year YYYY, season TBD' and routes to TBA.
    """
    cleaned = normalize_text(raw_time_begin)
    if not cleaned:
        return None

    season_text = SEASON_TEXT_RE.fullmatch(cleaned)
    if season_text:
        year = int(season_text.group(1))
        mo = SEASON_TEXT_TO_MONTH[season_text.group(2)]
        if year >= 2099:
            return ("tba", "tba")
        if category in MOVIE_PAGE_CATEGORIES:
            return ("movie", f"{year:04d}")
        return ("season", f"{year:04d}-{mo}")

    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})(.*)$", cleaned)
    if not m:
        return None
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    has_time = bool(m.group(4).strip())
    if year >= 2099:
        return ("tba", "tba")
    if category in MOVIE_PAGE_CATEGORIES:
        return ("movie", f"{year:04d}")
    if not (1 <= month <= 12):
        return None
    if month == 12 and day == 31 and not has_time:
        return ("tba", f"{year:04d}")
    return ("season", month_to_season_code(year, month))


def format_date_zh(date_obj: dt.date, include_year: bool = False) -> str:
    weekday = WEEKDAYS_ZH[date_obj.weekday()]
    if include_year:
        return f"{date_obj.year}/{date_obj.month:02d}/{date_obj.day:02d}（{weekday}）"
    return f"{date_obj.month:02d}/{date_obj.day:02d}（{weekday}）"


def format_datetime_zh(date_obj: dt.date, hour: int, minute: int) -> str:
    weekday = WEEKDAYS_ZH[date_obj.weekday()]
    return f"{date_obj.year}/{date_obj.month:02d}/{date_obj.day:02d} {hour:02d}:{minute:02d}（{weekday}）"


def build_category_tag_label(category: str, stream_platform: str | None) -> str:
    base = CATEGORY_LABELS.get(category, category)
    platform = normalize_text(stream_platform)
    if category == "WEB" and platform:
        return f"{base} · {platform}"
    return base


def build_meta_tags(
    *,
    episode: int | None,
    cour_type: str | None,
    release_mode: str | None,
    broadcast_slot: str | None,
    stream_platform: str | None,
    category: str | None = None,
) -> list[dict[str, str]]:
    tags: list[dict[str, str]] = []
    if cour_type and cour_type in COUR_TYPE_META:
        label, tone = COUR_TYPE_META[cour_type]
        tags.append({"label": label, "tone": tone})
    if release_mode and release_mode in RELEASE_MODE_META:
        label, tone = RELEASE_MODE_META[release_mode]
        tags.append({"label": label, "tone": tone})
    if isinstance(episode, int) and episode > 0:
        tags.append({"label": f"{episode}集", "tone": "ep"})
    slot = normalize_text(broadcast_slot)
    if slot:
        tags.append({"label": slot, "tone": "slot"})
    platform = normalize_text(stream_platform)
    if platform and category != "WEB":
        tags.append({"label": platform, "tone": "platform"})
    return tags


def format_optional_date_zh(iso_date: str | None, empty: str = "—") -> str:
    if not iso_date:
        return empty
    return format_date_zh(dt.date.fromisoformat(iso_date), include_year=True)


def compute_schedule_view(date_str: str | None, time_str: str | None) -> dict[str, Any]:
    """Precompute JST 30h/24h strings and exact UTC epoch ms for build-time rendering & client TZ switch."""
    if not date_str:
        if not time_str:
            return {
                "has_date": False,
                "has_time": False,
                "is_cross_day": False,
                "is_cross_year": False,
                "day_shift_jst": 0,
                "orig_display": "待定",
                "actual_display_jst": "待定",
                "movie_date_display": "待定",
                "actual_utc_ms": None,
                "time_only_minutes_jst": None,
                "actual_weekday_jst": "tbd",
            }
        hour, minute = (int(p) for p in time_str.split(":"))
        day_offset, hour_24 = divmod(hour, 24)
        return {
            "has_date": False,
            "has_time": True,
            "is_cross_day": day_offset > 0,
            "is_cross_year": False,
            "day_shift_jst": day_offset,
            "orig_display": f"日期待定 {hour:02d}:{minute:02d}",
            "actual_display_jst": f"日期待定 {hour_24:02d}:{minute:02d}",
            "movie_date_display": "待定",
            "actual_utc_ms": None,
            "time_only_minutes_jst": hour * 60 + minute,
            "actual_weekday_jst": "tbd",
        }

    orig_date = dt.date.fromisoformat(date_str)
    if not time_str:
        label = f"{format_date_zh(orig_date, include_year=True)}时间待定"
        return {
            "has_date": True,
            "has_time": False,
            "is_cross_day": False,
            "is_cross_year": False,
            "day_shift_jst": 0,
            "orig_display": label,
            "actual_display_jst": label,
            "movie_date_display": format_date_zh(orig_date, include_year=True),
            "actual_utc_ms": None,
            "time_only_minutes_jst": None,
            "actual_weekday_jst": str(PY_TO_JS_WEEKDAY[orig_date.weekday()]),
        }

    hour, minute = (int(p) for p in time_str.split(":"))
    day_offset, hour_24 = divmod(hour, 24)
    actual_date = orig_date + dt.timedelta(days=day_offset)
    is_cross_year = actual_date.year != orig_date.year
    actual_dt_jst = dt.datetime(
        actual_date.year, actual_date.month, actual_date.day, hour_24, minute, tzinfo=JST
    )
    utc_ms = int(actual_dt_jst.astimezone(UTC).timestamp() * 1000)

    return {
        "has_date": True,
        "has_time": True,
        "is_cross_day": day_offset > 0,
        "is_cross_year": is_cross_year,
        "day_shift_jst": day_offset,
        "orig_display": format_datetime_zh(orig_date, hour, minute),
        "actual_display_jst": format_datetime_zh(actual_date, hour_24, minute),
        "movie_date_display": format_date_zh(actual_date, include_year=True),
        "actual_utc_ms": utc_ms,
        "time_only_minutes_jst": None,
        "actual_weekday_jst": str(PY_TO_JS_WEEKDAY[actual_date.weekday()]),
    }


def compute_actual_sort_key(entry: dict[str, Any]) -> tuple[int, str, int, str, str]:
    """Sort by actual 24h JST datetime; same-day time-TBD after confirmed slots;
    date-TBD with known time before fully TBD.
    """
    date_str = entry["broadcast_date_jst"]
    time_str = entry["broadcast_time_30h"]

    if not date_str:
        if not time_str:
            return (1, "9999-12-31", 1, "99:99", entry["title_ja"])
        hour, minute = (int(part) for part in time_str.split(":"))
        hour_24 = hour % 24
        return (1, "9999-12-31", 0, f"{hour_24:02d}:{minute:02d}", entry["title_ja"])

    base_date = dt.date.fromisoformat(date_str)
    if not time_str:
        return (0, base_date.isoformat(), 1, "99:99", entry["title_ja"])

    hour, minute = (int(part) for part in time_str.split(":"))
    day_offset, hour_24 = divmod(hour, 24)
    actual_date = base_date + dt.timedelta(days=day_offset)
    return (0, actual_date.isoformat(), 0, f"{hour_24:02d}:{minute:02d}", entry["title_ja"])


def make_stable_id(title_ja: str) -> str:
    return hashlib.sha256(title_ja.encode("utf-8")).hexdigest()[:12]


def build_weekday_filters(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    counts: dict[str, int] = {key: 0 for key, _ in WEEKDAY_FILTER_ORDER}
    for entry in entries:
        key = entry["actual_weekday_jst"]
        if key in counts:
            counts[key] += 1

    items: list[dict[str, Any]] = [
        {"key": "all", "label": "全部", "count": len(entries), "show_count": False}
    ]
    for key, label in WEEKDAY_FILTER_ORDER:
        if key == "tbd" and counts[key] == 0:
            continue
        items.append({"key": key, "label": label, "count": counts[key], "show_count": True})
    return items


def build_category_filters(
    entries: list[dict[str, Any]], order: list[str] = SERIES_CATEGORY_ORDER
) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    for entry in entries:
        cat = entry["category"]
        counts[cat] = counts.get(cat, 0) + 1

    present = [cat for cat in order if counts.get(cat, 0) > 0]
    if len(present) <= 1:
        return []

    items: list[dict[str, Any]] = [
        {"key": "all", "label": "全分类", "count": len(entries), "show_count": False}
    ]
    for cat in present:
        items.append(
            {
                "key": cat,
                "label": CATEGORY_LABELS.get(cat, cat),
                "count": counts[cat],
                "show_count": True,
            }
        )
    return items


def write_route_stub(
    path: Path,
    *,
    title: str,
    page_mode: str,
    include_name: str,
    season_id: str | None = None,
    movie_year: str | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f'title: "{title}"',
        "layout: _default",
        f'page_mode: "{page_mode}"',
    ]
    if season_id:
        lines.append(f'season_id: "{season_id}"')
    if movie_year:
        lines.append(f'movie_year: "{movie_year}"')
    lines.extend(["---", f'{{{{ include "{include_name}" }}}}', ""])
    path.write_text("\n".join(lines), encoding="utf-8")


def has_column(cur: Any, table: str, column: str) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM information_schema.columns
        WHERE table_name = %s AND column_name = %s
        LIMIT 1
        """,
        (table, column),
    )
    return cur.fetchone() is not None


def cleanup_stale_routes(site_dir: Path, valid_seasons: set[str], valid_years: set[str]) -> None:
    for child in site_dir.iterdir():
        if child.is_dir() and SEASON_DIR_RE.fullmatch(child.name) and child.name not in valid_seasons:
            shutil.rmtree(child)
    movies_dir = site_dir / "movies"
    if movies_dir.exists():
        for child in movies_dir.iterdir():
            if child.is_dir() and YEAR_DIR_RE.fullmatch(child.name) and child.name not in valid_years:
                shutil.rmtree(child)


def cleanup_stale_json_dir(directory: Path, valid_stems: set[str]) -> None:
    if not directory.exists():
        return
    for child in directory.iterdir():
        if child.is_file() and child.suffix == ".json" and child.stem not in valid_stems:
            child.unlink()


def format_search_index_json(
    updated_at: str,
    pages: list[list[str]],
    items: list[list[Any]],
) -> str:
    """Format search-index.json with one compact JSON line per entry for clean git diffs."""
    lines: list[str] = [
        "{",
        f'"u":{json.dumps(updated_at, ensure_ascii=False)},',
        '"p":[',
    ]
    for idx, page in enumerate(pages):
        comma = "," if idx + 1 < len(pages) else ""
        lines.append(json.dumps(page, ensure_ascii=False, separators=(",", ":")) + comma)
    lines.append("],")
    lines.append('"i":[')
    for idx, item in enumerate(items):
        comma = "," if idx + 1 < len(items) else ""
        lines.append(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + comma)
    lines.append("]")
    lines.append("}")
    return "\n".join(lines) + "\n"


def build_watchlist_items(
    *,
    raw_records: list[dict[str, Any]],
    default_season: str,
    default_movie_year: str,
    current_year: int,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Build lightweight target watchlist for external crawlers (Dot/Cue) without DB access."""
    window_seasons = sorted(
        {
            r["bucket"]
            for r in raw_records
            if r["kind"] == "season" and r["bucket"] >= default_season
        }
    )
    items: list[dict[str, Any]] = []
    for r in raw_records:
        kind = r["kind"]
        bucket = r["bucket"]
        cat = r["category"]
        missing: list[str] = []

        if kind == "season" and bucket >= default_season:
            if not r["has_date"]:
                missing.append("time_begin_date")
            elif not r["has_time"] and cat == "TVA":
                missing.append("time_begin_clock")
            if r["episode"] is None:
                missing.append("episode")
            if not r["title_zh"]:
                missing.append("title_zh")
            if not r["official_site"]:
                missing.append("official_site")
            if not r["official_x"]:
                missing.append("official_x")
        elif kind == "tba" and r["tba_year"] is not None and current_year <= r["tba_year"] < 9999:
            missing.append("time_begin_date")
            if not r["title_zh"]:
                missing.append("title_zh")
            if not r["official_site"]:
                missing.append("official_site")
            if not r["official_x"]:
                missing.append("official_x")
        elif kind == "movie" and int(bucket) >= current_year - 1:
            if not r["has_date"]:
                missing.append("release_date")
            if not r.get("streaming_date"):
                missing.append("web")
            if not r.get("disc_release_date"):
                missing.append("disc_release")
            if not r["official_site"]:
                missing.append("official_site")
            if not r["official_x"]:
                missing.append("official_x")
        else:
            continue

        if not missing:
            continue

        item: dict[str, Any] = {
            "id": r["id"],
            "title": r["title_ja"],
            "title_zh": r["title_zh"],
            "category": cat,
            "bucket": f"tba-{r['tba_year']}" if kind == "tba" else (f"movies-{bucket}" if kind == "movie" else bucket),
            "time_begin": r["raw_time_begin"],
            "missing_fields": missing,
            "bgm_id": r["bgm_id"],
            "syoboi_tid": r["syoboi_tid"],
            "official_site": r["official_site"],
            "official_x": r["official_x"],
        }
        if kind == "movie":
            item["web"] = r.get("streaming_date")
            item["disc_release"] = r.get("disc_release_date")
            if r.get("web_note"):
                item["web_note"] = r["web_note"]
            if r.get("broadcast_note"):
                item["broadcast_note"] = r["broadcast_note"]
        else:
            item["episode"] = r["episode"]
            item["cour_type"] = r.get("cour_type")
            item["broadcast_slot"] = r.get("broadcast_slot")
            if r.get("broadcast_note"):
                item["broadcast_note"] = r["broadcast_note"]

        items.append(item)

    items.sort(key=lambda x: (x["bucket"], x["time_begin"] or "", x["title"]))
    return window_seasons, items


def choose_default_season(season_codes: list[str], now_jst: dt.datetime, requested: str | None) -> str:
    if requested and requested in season_codes:
        return requested
    current_code = month_to_season_code(now_jst.year, now_jst.month)
    if current_code in season_codes:
        return current_code
    # Fall back to closest season <= current, else newest available
    earlier = [s for s in season_codes if s <= current_code]
    return max(earlier) if earlier else season_codes[0]


def export_site(
    env_path: Path,
    site_dir: Path,
    *,
    min_year: int = 2018,
    default_season: str | None = None,
    default_movie_year: str | None = None,
) -> None:
    data_dir = site_dir / ".lunet" / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    now_jst = dt.datetime.now(tz=JST).replace(microsecond=0)
    updated_at = now_jst.isoformat()
    updated_at_display = now_jst.strftime("%Y-%m-%d %H:%M")

    season_buckets: dict[str, list[dict[str, Any]]] = {}
    movie_buckets: dict[str, list[dict[str, Any]]] = {}
    tba_entries: list[dict[str, Any]] = []
    watchlist_candidates: list[dict[str, Any]] = []

    skipped_counts = {"empty_time": 0, "pre_min_year": 0, "invalid_url": 0}
    seen_ids: set[str] = set()
    min_season = f"{min_year:04d}-01"

    with connect_db(env_path, read_only=True) as conn:
        with conn.cursor() as cur:
            disc_col_expr = "disc_release" if has_column(cur, "anime_list", "disc_release") else "NULL::date"
            cour_col_expr = "cour_type::text" if has_column(cur, "anime_list", "cour_type") else "NULL::text"
            release_col_expr = "release_mode::text" if has_column(cur, "anime_list", "release_mode") else "NULL::text"
            slot_col_expr = "broadcast_slot" if has_column(cur, "anime_list", "broadcast_slot") else "NULL::text"
            plat_col_expr = "stream_platform" if has_column(cur, "anime_list", "stream_platform") else "NULL::text"
            note_col_expr = "broadcast_note" if has_column(cur, "anime_list", "broadcast_note") else "NULL::text"
            web_note_col_expr = "web_note" if has_column(cur, "anime_list", "web_note") else "NULL::text"
            bgm_col_expr = "bgm_id" if has_column(cur, "anime_list", "bgm_id") else "NULL::integer"
            syoboi_col_expr = "syoboi_tid" if has_column(cur, "anime_list", "syoboi_tid") else "NULL::integer"
            cur.execute(
                f"""
                SELECT title, title_chi, atype, time_begin, web, {disc_col_expr},
                       official_site, official_twi, episode,
                       {cour_col_expr}, {release_col_expr}, {slot_col_expr}, {plat_col_expr}, {note_col_expr},
                       {web_note_col_expr}, {bgm_col_expr}, {syoboi_col_expr}
                FROM anime_list
                ORDER BY time_begin ASC NULLS LAST, title ASC
                """
            )
            rows = cur.fetchall()

    for (
        title,
        title_chi,
        atype,
        time_begin,
        web,
        disc_release,
        official_site,
        official_twi,
        episode,
        cour_type,
        release_mode,
        broadcast_slot,
        stream_platform,
        broadcast_note,
        web_note,
        bgm_id,
        syoboi_tid,
    ) in rows:
        title_ja = normalize_text(title)
        if not title_ja:
            continue

        category = normalize_category(atype)
        bucket = classify_bucket(time_begin, category)
        if bucket is None:
            skipped_counts["empty_time"] += 1
            continue

        kind, key = bucket
        if kind == "season" and key < min_season:
            skipped_counts["pre_min_year"] += 1
            continue
        if kind == "movie" and int(key) < min_year:
            skipped_counts["pre_min_year"] += 1
            continue

        entry_id = make_stable_id(title_ja)
        if entry_id in seen_ids:
            raise ValueError(f"Duplicate entry ID {entry_id} for {title_ja!r}")
        seen_ids.add(entry_id)

        date_str, time_str = parse_time_begin(time_begin, is_movie=(category in MOVIE_PAGE_CATEGORIES))
        view = compute_schedule_view(date_str, time_str)
        title_zh = normalize_text(title_chi)

        site_url = normalize_url(official_site, strict=False)
        if official_site and official_site.strip() and site_url is None:
            skipped_counts["invalid_url"] += 1
        x_url = normalize_url(official_twi, is_x=True, strict=False)
        if official_twi and official_twi.strip() and x_url is None:
            skipped_counts["invalid_url"] += 1

        streaming_date = parse_flexible_date(web)
        disc_release_date = parse_flexible_date(disc_release)
        meta_tags = (
            []
            if category in MOVIE_PAGE_CATEGORIES
            else build_meta_tags(
                episode=episode,
                cour_type=cour_type,
                release_mode=release_mode,
                broadcast_slot=broadcast_slot,
                stream_platform=stream_platform,
                category=category,
            )
        )
        note_text = normalize_text(broadcast_note)
        web_note_text = normalize_text(web_note)

        entry = {
            "id": entry_id,
            "anchor": f"item-{entry_id}",
            "category": category,
            "category_label": CATEGORY_LABELS.get(category, category),
            "category_tag_label": build_category_tag_label(category, stream_platform),
            "show_category_tag": category != "TVA",
            "title_ja": title_ja,
            "title_zh": title_zh,
            "meta_tags": meta_tags,
            "broadcast_note": note_text,
            "broadcast_date_jst": date_str,
            "broadcast_time_30h": time_str,
            "streaming_date_jst": streaming_date,
            "streaming_date_display": format_optional_date_zh(streaming_date),
            "has_streaming_date": bool(streaming_date),
            "disc_release_date_jst": disc_release_date,
            "disc_release_date_display": format_optional_date_zh(disc_release_date),
            "has_disc_release_date": bool(disc_release_date),
            "official_site_url": site_url,
            "official_x_url": x_url,
            "has_links": bool(site_url or x_url),
            **view,
        }
        if web_note_text:
            entry["web_note"] = web_note_text

        tba_year: int | None = None
        if kind == "tba":
            if key != "tba":
                tba_year = int(key)
                entry["tba_year"] = tba_year
                entry["orig_display"] = f"{key}年 待定"
                entry["actual_display_jst"] = f"{key}年 待定"
            else:
                tba_year = 9999
                entry["tba_year"] = 9999
            tba_entries.append(entry)
        elif kind == "movie":
            movie_buckets.setdefault(key, []).append(entry)
        else:
            season_buckets.setdefault(key, []).append(entry)

        watchlist_candidates.append(
            {
                "id": entry_id,
                "kind": kind,
                "bucket": key,
                "tba_year": tba_year,
                "title_ja": title_ja,
                "title_zh": title_zh,
                "category": category,
                "raw_time_begin": normalize_text(time_begin),
                "has_date": view["has_date"],
                "has_time": view["has_time"],
                "episode": episode if isinstance(episode, int) and episode > 0 else None,
                "cour_type": cour_type,
                "broadcast_slot": normalize_text(broadcast_slot),
                "broadcast_note": note_text,
                "web_note": web_note_text,
                "streaming_date": streaming_date,
                "disc_release_date": disc_release_date,
                "bgm_id": int(bgm_id) if bgm_id is not None else None,
                "syoboi_tid": int(syoboi_tid) if syoboi_tid is not None else None,
                "official_site": site_url,
                "official_x": x_url,
            }
        )

    sorted_seasons = sorted(season_buckets.keys(), reverse=True)
    sorted_movie_years = sorted(movie_buckets.keys(), reverse=True)
    if not sorted_seasons:
        raise ValueError("No season entries found to export")

    chosen_default_season = choose_default_season(sorted_seasons, now_jst, default_season)
    chosen_default_movie_year = (
        default_movie_year
        if default_movie_year and default_movie_year in movie_buckets
        else (
            chosen_default_season[:4]
            if chosen_default_season[:4] in movie_buckets
            else sorted_movie_years[0]
        )
    )

    movie_year_set = set(sorted_movie_years)
    year_to_schedule_url: dict[str, str] = {}
    for code in sorted_seasons:
        yr = code[:4]
        if yr not in year_to_schedule_url:
            year_to_schedule_url[yr] = f"/{code}/"
    year_to_schedule_url[chosen_default_season[:4]] = f"/{chosen_default_season}/"

    cleanup_stale_routes(site_dir, set(sorted_seasons), movie_year_set)

    season_list: list[dict[str, Any]] = []
    by_season: dict[str, dict[str, Any]] = {}
    movie_year_list: list[dict[str, Any]] = []
    movies_by_year: dict[str, dict[str, Any]] = {}

    # Compact search index: shared page table p = [[label, path], ...] and compact rows i = [...]
    search_pages: list[list[str]] = []
    search_items: list[list[Any]] = []

    def add_search_page(label: str, path: str) -> int:
        search_pages.append([label, path])
        return len(search_pages) - 1

    # 1. Build seasons
    for season_code in sorted_seasons:
        entries = season_buckets[season_code]
        entries.sort(key=compute_actual_sort_key)
        label = season_code_label(season_code)
        season_year = season_code[:4]
        movies_url = (
            f"/movies/{season_year}/"
            if season_year in movie_year_set
            else f"/movies/{chosen_default_movie_year}/"
        )

        legacy_movies_dir = site_dir / season_code / "movies"
        if legacy_movies_dir.exists():
            shutil.rmtree(legacy_movies_dir)

        season_list.append(
            {
                "season": season_code,
                "label": label,
                "schedule_count": len(entries),
                "schedule_url": f"/{season_code}/",
                "movies_url": movies_url,
            }
        )
        by_season[season_code] = {
            "season": season_code,
            "label": label,
            "ref_date_iso": f"{season_code}-15",
            "schedule_count": len(entries),
            "movies_url": movies_url,
            "weekday_filters": build_weekday_filters(entries),
            "category_filters": build_category_filters(entries, SERIES_CATEGORY_ORDER),
            "schedule_entries": entries,
        }

        page_idx = add_search_page(label, f"/{season_code}/")
        for e in entries:
            search_items.append(
                [
                    e["id"],
                    e["title_ja"],
                    e["title_zh"] or "",
                    e["category_label"],
                    page_idx,
                    e["orig_display"],
                ]
            )

        write_route_stub(
            site_dir / season_code / "index.sbn-html",
            title=f"{label} 日本动画番组表",
            page_mode="schedule",
            include_name="schedule_page.sbn-html",
            season_id=season_code,
        )

    # 2. Build yearly movies
    for year in sorted_movie_years:
        movie_entries = movie_buckets[year]
        movie_entries.sort(key=compute_actual_sort_key)
        schedule_url = year_to_schedule_url.get(year, f"/{chosen_default_season}/")

        movie_year_list.append(
            {
                "year": year,
                "label": f"{year} 年",
                "movie_count": len(movie_entries),
                "movies_url": f"/movies/{year}/",
                "schedule_url": schedule_url,
            }
        )
        movies_by_year[year] = {
            "year": year,
            "label": f"{year} 年",
            "movie_count": len(movie_entries),
            "schedule_url": schedule_url,
            "category_filters": build_category_filters(movie_entries, MOVIE_CATEGORY_ORDER),
            "movie_entries": movie_entries,
        }

        page_idx = add_search_page(f"{year} 剧场版", f"/movies/{year}/")
        for e in movie_entries:
            search_items.append(
                [
                    e["id"],
                    e["title_ja"],
                    e["title_zh"] or "",
                    e["category_label"],
                    page_idx,
                    e["movie_date_display"],
                ]
            )

        write_route_stub(
            site_dir / "movies" / year / "index.sbn-html",
            title=f"{year} 年剧场版 - 日本动画番组表",
            page_mode="movies",
            include_name="movies_page.sbn-html",
            movie_year=year,
        )

    # 3. Build TBA (2099 + year-only YYYY-12-31 series)
    tba_entries.sort(
        key=lambda e: (
            e.get("tba_year", 9999),
            0 if e["has_time"] else 1,
            TBA_CATEGORY_ORDER.index(e["category"]) if e["category"] in TBA_CATEGORY_ORDER else 99,
            compute_actual_sort_key(e),
        )
    )
    tba_page_idx = add_search_page("未定档", "/tba/")
    for e in tba_entries:
        search_items.append(
            [
                e["id"],
                e["title_ja"],
                e["title_zh"] or "",
                e["category_label"],
                tba_page_idx,
                e["orig_display"],
            ]
        )

    tba_data = {
        "count": len(tba_entries),
        "schedule_url": f"/{chosen_default_season}/",
        "movies_url": f"/movies/{chosen_default_movie_year}/",
        "category_filters": build_category_filters(tba_entries, TBA_CATEGORY_ORDER),
        "entries": tba_entries,
    }

    # Root default pages + TBA page
    write_route_stub(
        site_dir / "index.sbn-html",
        title=f"{season_code_label(chosen_default_season)} 日本动画番组表",
        page_mode="schedule",
        include_name="schedule_page.sbn-html",
        season_id=chosen_default_season,
    )
    write_route_stub(
        site_dir / "movies" / "index.sbn-html",
        title=f"{chosen_default_movie_year} 年剧场版 - 日本动画番组表",
        page_mode="movies",
        include_name="movies_page.sbn-html",
        movie_year=chosen_default_movie_year,
    )
    write_route_stub(
        site_dir / "tba" / "index.sbn-html",
        title="未定档 - 日本动画番组表",
        page_mode="tba",
        include_name="tba_page.sbn-html",
    )

    # Write split Lunet data files (meta.json + seasons/<YYYY-MM>.json + movies/<YYYY>.json + tba.json)
    legacy_schedule = data_dir / "schedule.json"
    if legacy_schedule.exists():
        legacy_schedule.unlink()

    meta_payload = {
        "default_season": chosen_default_season,
        "default_movie_year": chosen_default_movie_year,
        "updated_at": updated_at,
        "updated_at_display": updated_at_display,
        "seasons": season_list,
        "movie_years": movie_year_list,
    }
    meta_file = data_dir / "meta.json"
    meta_file.write_text(
        json.dumps(meta_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    seasons_data_dir = data_dir / "seasons"
    seasons_data_dir.mkdir(parents=True, exist_ok=True)
    cleanup_stale_json_dir(seasons_data_dir, set(sorted_seasons))
    seasons_bytes = 0
    for season_code, season_obj in by_season.items():
        sf = seasons_data_dir / f"{season_code}.json"
        text = json.dumps(season_obj, ensure_ascii=False, indent=2) + "\n"
        sf.write_text(text, encoding="utf-8")
        seasons_bytes += len(text.encode("utf-8"))

    movies_data_dir = data_dir / "movies"
    movies_data_dir.mkdir(parents=True, exist_ok=True)
    cleanup_stale_json_dir(movies_data_dir, set(sorted_movie_years))
    movies_bytes = 0
    for year, movie_obj in movies_by_year.items():
        mf = movies_data_dir / f"{year}.json"
        text = json.dumps(movie_obj, ensure_ascii=False, indent=2) + "\n"
        mf.write_text(text, encoding="utf-8")
        movies_bytes += len(text.encode("utf-8"))

    tba_file = data_dir / "tba.json"
    tba_file.write_text(
        json.dumps(tba_data, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    search_file = site_dir / "search-index.json"
    search_file.write_text(
        format_search_index_json(updated_at, search_pages, search_items),
        encoding="utf-8",
    )

    wl_seasons, wl_items = build_watchlist_items(
        raw_records=watchlist_candidates,
        default_season=chosen_default_season,
        default_movie_year=chosen_default_movie_year,
        current_year=now_jst.year,
    )
    watchlist_file = site_dir / "watchlist.json"
    watchlist_payload = {
        "schema_version": 1,
        "generated_at": updated_at,
        "default_season": chosen_default_season,
        "window_seasons": wl_seasons,
        "total_items": len(wl_items),
        "items": wl_items,
    }
    watchlist_file.write_text(
        json.dumps(watchlist_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    total_series = sum(len(v) for v in season_buckets.values())
    total_movies = sum(len(v) for v in movie_buckets.values())
    print(
        f"Exported {len(sorted_seasons)} seasons ({total_series} series, default={chosen_default_season}), "
        f"{len(sorted_movie_years)} movie years ({total_movies} movies, default={chosen_default_movie_year}), "
        f"TBA={len(tba_entries)}"
    )
    print(f"Skipped/cleaned: {skipped_counts}")
    print(
        f"Wrote split Lunet data -> {data_dir} "
        f"(meta={meta_file.stat().st_size / 1024:.1f} KB, "
        f"{len(by_season)} seasons={seasons_bytes / 1024:.1f} KB, "
        f"{len(movies_by_year)} movies={movies_bytes / 1024:.1f} KB, "
        f"tba={tba_file.stat().st_size / 1024:.1f} KB)"
    )
    print(
        f"Wrote line-per-entry search index ({len(search_items)} items) -> "
        f"{search_file} ({search_file.stat().st_size / 1024:.1f} KB)"
    )
    print(
        f"Wrote crawler watchlist ({len(wl_items)} items across {wl_seasons}) -> "
        f"{watchlist_file} ({watchlist_file.stat().st_size / 1024:.1f} KB)"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto-export all anime seasons, movie years, and TBA for Lunet.")
    parser.add_argument("--env", type=Path, default=Path("env.txt"), help="Path to env.txt")
    parser.add_argument("--site", type=Path, default=Path("site"), help="Lunet site input directory")
    parser.add_argument("--min-year", type=int, default=2018, help="Earliest year to export (default: 2018)")
    parser.add_argument("--default-season", type=str, default=None, help="Override default landing season (e.g. 2027-01)")
    parser.add_argument("--default-movie-year", type=str, default=None, help="Override default movie year (e.g. 2027)")
    args = parser.parse_args()
    export_site(
        args.env,
        args.site,
        min_year=args.min_year,
        default_season=args.default_season,
        default_movie_year=args.default_movie_year,
    )


if __name__ == "__main__":
    main()
