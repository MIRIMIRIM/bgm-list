#!/usr/bin/env python3
"""Read-only AniList batch fetcher & full-table validator for public.anime_list.

Validates title_eng, official_site, and official_twi against AniList GraphQL API:
- Fetches AniList anime metadata in paginated yearly + NOT_YET_RELEASED slices
  (3 pages = 150 anime per GraphQL request) and caches locally under .cache/anilist/.
- Optionally runs batched aliased GraphQL searches for any DB rows unmatched by the
  cached catalog (e.g., pre-2017 works or unusual spellings) and caches those too.
- Matches DB rows against AniList using Japanese/English/Romaji/synonym indices,
  season/part tags, format compatibility, and air-date proximity.
- Writes three UTF-8-SIG TSV reports under work/:
    1. anilist_audit_all.tsv        - Full audit of every row in scope
    2. anilist_audit_issues.tsv     - Rows with missing fields, conflicts, or match flags
    3. anilist_fill_high_conf.tsv   - High-confidence empty-column fill plan compatible
                                      with scripts/apply_plan.py (dry-run by default)
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import difflib
import json
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bgm_match import (  # noqa: E402
    classify_db_time_begin,
    clean_http_url,
    katamod_title,
    loose_title,
    main_head_key,
    norm_title,
    season_norm_title,
)
from db_config import connect_db  # noqa: E402

ANILIST_URL = "https://graphql.anilist.co"
USER_AGENT = "bgm-list-anilist-audit/1.0"
DEFAULT_CACHE_DIR = Path(".cache/anilist")
DEFAULT_FORMATS = ["TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA"]

ATYPE_TO_AL_FORMATS: dict[str, set[str]] = {
    "TVA": {"TV", "TV_SHORT"},
    "WEB": {"ONA", "TV_SHORT", "TV"},
    "MOV": {"MOVIE"},
    "OVA": {"OVA", "SPECIAL"},
    "OAD": {"OVA", "SPECIAL"},
    "TVSP": {"SPECIAL", "TV_SHORT", "OVA"},
    "SP": {"SPECIAL", "TV_SHORT", "OVA"},
}

MEDIA_FIELDS = """
id
idMal
format
status
countryOfOrigin
seasonYear
startDate { year month day }
title { native romaji english }
synonyms
externalLinks { site url type language notes isDisabled }
""".strip()

FLEX_DATE_RE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
X_HANDLE_RE = re.compile(r"^(?:[@＠])?([A-Za-z0-9_]{1,20})$")
X_NON_PROFILE_SEGMENTS = {
    "i",
    "intent",
    "hashtag",
    "search",
    "home",
    "share",
    "explore",
    "settings",
    "notifications",
    "messages",
    "compose",
    "login",
    "signup",
}
SEASON_EXT_RE = re.compile(
    r"(?:第\s*(\d+)\s*[期季幕]|(\d+)\s*[期季]|season\s*(\d+)|(\d+)(?:st|nd|rd|th)\s*season)",
    re.IGNORECASE,
)
PART_EXT_RE = re.compile(
    r"(?:第\s*(\d+)\s*(?:クール|部)|(?:part|cour)\s*(\d+))",
    re.IGNORECASE,
)
EN_HANDLE_HINT_RE = re.compile(r"(?:_en|_eng|_us|_usa|_global|_na|english)$", re.IGNORECASE)
NON_JP_HOST_HINT_RE = re.compile(
    r"(?:crunchyroll|funimation|aniplexusa|viz\.com|sentai|hidive|netflix|disneyplus|hulu|bilibili\.tv|aniplus|muse)",
    re.IGNORECASE,
)
JP_PREF_LANGUAGES = {"Japanese"}
ORIGIN_TO_LANGUAGE = {
    "JP": "Japanese",
    "CN": "Chinese",
    "TW": "Chinese",
    "KR": "Korean",
}

AUDIT_FIELDS = [
    "db_title",
    "old_time_begin",
    "atype",
    "match",
    "anilist_id",
    "mal_id",
    "al_country",
    "al_format",
    "al_status",
    "al_date",
    "al_title_native",
    "al_title_romaji",
    "al_title_eng",
    "db_title_eng",
    "title_eng_status",
    "new_title_eng",
    "db_official_site",
    "al_official_site",
    "al_site_lang",
    "site_status",
    "new_official_site",
    "db_official_twi",
    "al_official_twi",
    "al_twi_lang",
    "twi_status",
    "new_official_twi",
    "flags",
    "alts",
]

HIGH_CONF_FIELDS = [
    "db_title",
    "old_time_begin",
    "atype",
    "match",
    "anilist_id",
    "mal_id",
    "al_title_native",
    "al_date",
    "new_title_eng",
    "new_official_site",
    "new_official_twi",
    "flags",
]


def extract_season_part_tag(text: str) -> tuple[str, str]:
    nfkc = unicodedata.normalize("NFKC", text or "")
    s_tag = ""
    m = SEASON_EXT_RE.search(nfkc)
    if m:
        s_tag = f"s{int(next(g for g in m.groups() if g))}"
    p_tag = ""
    mp = PART_EXT_RE.search(nfkc)
    if mp:
        p_tag = f"p{int(next(g for g in mp.groups() if g))}"
    return s_tag, p_tag


def format_fuzzy_date(fd: dict[str, Any] | None) -> str:
    if not isinstance(fd, dict) or not fd.get("year"):
        return ""
    year = int(fd["year"])
    month = fd.get("month")
    day = fd.get("day")
    if month and day:
        return f"{year:04d}-{int(month):02d}-{int(day):02d}"
    if month:
        return f"{year:04d}-{int(month):02d}"
    return f"{year:04d}"


def fuzzy_date_to_approx_date(fd: dict[str, Any] | None) -> dt.date | None:
    if not isinstance(fd, dict) or not fd.get("year"):
        return None
    year = int(fd["year"])
    month = int(fd.get("month") or 6)
    day = int(fd.get("day") or 15)
    try:
        return dt.date(year, month, day)
    except ValueError:
        try:
            return dt.date(year, min(max(month, 1), 12), 1)
        except ValueError:
            return None


def normalize_eng_for_cmp(text: str | None) -> str:
    s = unicodedata.normalize("NFKC", text or "").strip()
    if not s:
        return ""
    s = s.replace("’", "'").replace("‘", "'").replace("`", "'").replace("′", "'")
    s = s.replace("“", '"').replace("”", '"')
    s = re.sub(r"[–—―−]", "-", s)
    s = re.sub(r"\s+", " ", s)
    return s.casefold()


def normalize_eng_alnum(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", normalize_eng_for_cmp(text))


def is_distinct_title_eng(candidate: str | None, db_title: str, db_title_chi: str | None) -> bool:
    cleaned = (candidate or "").strip()
    if not cleaned:
        return False
    low = cleaned.casefold()
    if low == (db_title or "").strip().casefold():
        return False
    if db_title_chi and low == db_title_chi.strip().casefold():
        return False
    return True


def compare_title_eng(
    db_title: str,
    db_title_chi: str | None,
    db_title_eng: str | None,
    al_eng: str | None,
    al_romaji: str | None,
) -> tuple[str, str]:
    db_e = (db_title_eng or "").strip()
    al_e = (al_eng or "").strip()
    al_r = (al_romaji or "").strip()

    if not db_e:
        if al_e:
            if is_distinct_title_eng(al_e, db_title, db_title_chi):
                return "missing_in_db", al_e
            return "al_same_as_db_title", ""
        return "both_empty", ""

    if db_e.casefold() == (db_title or "").strip().casefold():
        if al_e and is_distinct_title_eng(al_e, db_title, db_title_chi):
            return "dup_of_ja", ""
        return "dup_of_ja", ""

    if not al_e:
        if al_r and (
            normalize_eng_for_cmp(db_e) == normalize_eng_for_cmp(al_r)
            or (normalize_eng_alnum(db_e) and normalize_eng_alnum(db_e) == normalize_eng_alnum(al_r))
        ):
            return "match_romaji", ""
        return "al_empty", ""

    if normalize_eng_for_cmp(db_e) == normalize_eng_for_cmp(al_e):
        return "match", ""
    alnum_db = normalize_eng_alnum(db_e)
    alnum_al = normalize_eng_alnum(al_e)
    if alnum_db and alnum_db == alnum_al:
        return "match_punct", ""

    if al_r and (
        normalize_eng_for_cmp(db_e) == normalize_eng_for_cmp(al_r)
        or (alnum_db and alnum_db == normalize_eng_alnum(al_r))
    ):
        return "romaji_instead_of_eng", ""

    return "diff", ""


def extract_x_handle(raw: str | None) -> str | None:
    cleaned = (raw or "").strip()
    if not cleaned or FLEX_DATE_RE.fullmatch(cleaned):
        return None
    m = X_HANDLE_RE.fullmatch(cleaned)
    if m:
        handle = m.group(1)
        return None if handle.lower() in X_NON_PROFILE_SEGMENTS else handle
    url = clean_http_url(cleaned)
    if not url:
        return None
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host not in ("x.com", "www.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com", "mobile.x.com"):
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None
    first = parts[0].lstrip("@")
    if first.lower() in X_NON_PROFILE_SEGMENTS:
        return None
    # Ignore direct tweet/status URLs if path has /status/<id>
    if len(parts) >= 2 and parts[1].lower() == "status":
        return None
    if re.fullmatch(r"[A-Za-z0-9_]{1,20}", first):
        return first
    return None


def canonical_x_url(raw: str | None) -> str:
    handle = extract_x_handle(raw)
    return f"https://x.com/{handle}" if handle else ""


def canonical_url_parts(raw: str | None) -> tuple[str, str] | None:
    cleaned = (raw or "").strip()
    if not cleaned or FLEX_DATE_RE.fullmatch(cleaned):
        return None
    url = clean_http_url(cleaned)
    if not url:
        return None
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if host.endswith(":80") or host.endswith(":443"):
        host = host.rsplit(":", 1)[0]
    path = parsed.path or ""
    path = re.sub(r"/(?:index\.(?:html?|php))$", "", path, flags=re.IGNORECASE)
    path = path.rstrip("/")
    return host, path


def registrable_domain(host: str) -> str:
    parts = host.split(".")
    if len(parts) >= 3 and parts[-1] == "jp" and parts[-2] in ("co", "ne", "or", "ac", "go", "gr", "ed", "ad"):
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def is_preferred_link_language(lang: str | None, country: str | None) -> bool:
    norm_lang = (lang or "").strip()
    if not norm_lang:
        return True
    want = ORIGIN_TO_LANGUAGE.get((country or "JP").upper())
    if want:
        return norm_lang.casefold() == want.casefold()
    return True


def extract_official_site(
    external_links: list[dict[str, Any]] | None,
    country_of_origin: str | None = "JP",
) -> tuple[str, str]:
    candidates: list[tuple[int, str, str]] = []
    want_lang = ORIGIN_TO_LANGUAGE.get((country_of_origin or "JP").upper(), "Japanese")

    for link in external_links or []:
        if not isinstance(link, dict) or link.get("isDisabled"):
            continue
        site = (link.get("site") or "").strip().casefold()
        if site != "official site":
            continue
        url = clean_http_url(link.get("url"))
        if not url:
            continue
        lang = (link.get("language") or "").strip()
        notes = (link.get("notes") or "").strip().casefold()
        host = urlparse(url).netloc.lower()

        if lang.casefold() == want_lang.casefold():
            prio = 0
        elif not lang:
            if (country_of_origin or "JP").upper() == "JP":
                if host.endswith(".jp") or host.endswith(".tv") or host.endswith(".net") or host.endswith(".com"):
                    prio = 1 if not NON_JP_HOST_HINT_RE.search(host) else 4
                else:
                    prio = 2
            else:
                prio = 1
        elif lang.casefold() == "japanese":
            prio = 2
        else:
            prio = 5

        if any(k in notes for k in ("english", "us ", "north america", "global", "overseas")):
            prio += 3
        if NON_JP_HOST_HINT_RE.search(host):
            prio += 3

        candidates.append((prio, url, lang or "Unknown"))

    if not candidates:
        return "", ""
    candidates.sort(key=lambda x: x[0])
    _, url, lang = candidates[0]
    return url, lang


def extract_official_twitter(
    external_links: list[dict[str, Any]] | None,
    country_of_origin: str | None = "JP",
) -> tuple[str, str]:
    candidates: list[tuple[int, str, str]] = []
    want_lang = ORIGIN_TO_LANGUAGE.get((country_of_origin or "JP").upper(), "Japanese")

    for link in external_links or []:
        if not isinstance(link, dict) or link.get("isDisabled"):
            continue
        site = (link.get("site") or "").strip().casefold()
        raw_url = (link.get("url") or "").strip()
        parsed_host = urlparse(clean_http_url(raw_url)).netloc.lower() if raw_url else ""
        if site not in ("twitter", "x") and parsed_host not in (
            "twitter.com",
            "www.twitter.com",
            "x.com",
            "www.x.com",
        ):
            continue
        handle = extract_x_handle(raw_url)
        if not handle:
            continue
        x_url = f"https://x.com/{handle}"
        lang = (link.get("language") or "").strip()
        notes = (link.get("notes") or "").strip().casefold()

        if lang.casefold() == want_lang.casefold():
            prio = 0
        elif not lang:
            prio = 1
        elif lang.casefold() == "japanese":
            prio = 2
        else:
            prio = 5

        if (country_of_origin or "JP").upper() == "JP" and (
            EN_HANDLE_HINT_RE.search(handle)
            or any(k in notes for k in ("english", "us ", "north america", "global", "overseas"))
        ):
            prio += 3

        candidates.append((prio, x_url, lang or "Unknown"))

    if not candidates:
        return "", ""
    candidates.sort(key=lambda x: x[0])
    _, url, lang = candidates[0]
    return url, lang


def compare_official_site(
    db_site: str | None,
    al_site: str | None,
    al_lang: str | None,
    country: str | None,
) -> tuple[str, str]:
    db_s = (db_site or "").strip()
    al_s = (al_site or "").strip()
    lang_ok = al_lang in ("", "Unknown") or is_preferred_link_language(al_lang, country)

    if not db_s:
        if not al_s:
            return "both_empty", ""
        if not lang_ok:
            return "non_jp_only", ""
        return "missing_in_db", al_s

    db_parts = canonical_url_parts(db_s)
    if db_parts is None:
        return "invalid_in_db", (al_s if al_s and lang_ok else "")

    if not al_s:
        return "al_empty", ""
    if not lang_ok:
        return "al_non_jp_only", ""

    al_parts = canonical_url_parts(al_s)
    if al_parts is None:
        return "al_empty", ""

    if db_s == al_s:
        return "match", ""
    if db_parts == al_parts:
        return "match_norm", ""
    if db_parts[0] == al_parts[0] or registrable_domain(db_parts[0]) == registrable_domain(al_parts[0]):
        return "same_domain_diff_path", ""
    return "diff_domain", ""


def compare_official_twi(
    db_twi: str | None,
    al_twi: str | None,
    al_lang: str | None,
    country: str | None,
) -> tuple[str, str]:
    db_t = (db_twi or "").strip()
    al_t = (al_twi or "").strip()
    lang_ok = al_lang in ("", "Unknown") or is_preferred_link_language(al_lang, country)

    if not db_t:
        if not al_t:
            return "both_empty", ""
        if not lang_ok:
            return "non_jp_only", ""
        return "missing_in_db", al_t

    db_handle = extract_x_handle(db_t)
    if db_handle is None:
        return "invalid_in_db", (al_t if al_t and lang_ok else "")

    if not al_t:
        return "al_empty", ""
    if not lang_ok:
        return "al_non_jp_only", ""

    al_handle = extract_x_handle(al_t)
    if al_handle is None:
        return "al_empty", ""

    if db_handle.casefold() == al_handle.casefold():
        return "match", ""
    return "diff_handle", ""


class AniListClient:
    """Polite rate-limit-aware GraphQL client for AniList."""

    def __init__(
        self,
        url: str = ANILIST_URL,
        *,
        timeout: int = 30,
        max_retries: int = 6,
        min_delay: float = 0.0,
    ) -> None:
        self.url = url
        self.timeout = timeout
        self.max_retries = max_retries
        self.min_delay = min_delay
        self._last_req_ts: float = 0.0
        self._rate_limit: int = 30
        self._rate_remaining: int = 30
        self._rate_reset: float = 0.0
        self.request_count: int = 0

    def _pace(self) -> None:
        now = time.monotonic()
        if self._rate_remaining <= 2 and self._rate_reset > time.time():
            wait = max(0.0, self._rate_reset - time.time()) + 1.5
            print(f"  [anilist] rate limit nearly exhausted; sleeping {wait:.1f}s...", flush=True)
            time.sleep(wait)
            self._last_req_ts = time.monotonic()
            return
        # Target slightly below limit (e.g., 30 req/min -> ~2.15s/req; 90 req/min -> ~0.72s/req)
        target_interval = max(self.min_delay, 62.0 / max(self._rate_limit - 1, 1))
        elapsed = now - self._last_req_ts
        if self._last_req_ts > 0 and elapsed < target_interval:
            time.sleep(target_interval - elapsed)

    def query(self, gql: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = json.dumps({"query": gql, "variables": variables or {}}).encode("utf-8")

        for attempt in range(1, self.max_retries + 1):
            self._pace()
            req = urllib.request.Request(
                self.url,
                data=payload,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": USER_AGENT,
                },
            )
            self._last_req_ts = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    self.request_count += 1
                    lim = resp.headers.get("X-RateLimit-Limit")
                    rem = resp.headers.get("X-RateLimit-Remaining")
                    rst = resp.headers.get("X-RateLimit-Reset")
                    if lim and lim.isdigit():
                        self._rate_limit = int(lim)
                    if rem and rem.isdigit():
                        self._rate_remaining = int(rem)
                    if rst and rst.isdigit():
                        self._rate_reset = float(rst)
                    body = json.loads(resp.read().decode("utf-8"))
                    if body.get("errors"):
                        raise RuntimeError(f"AniList GraphQL errors: {body['errors']}")
                    return body["data"]
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:400]
                except Exception:
                    pass
                if exc.code == 429:
                    retry_after = exc.headers.get("Retry-After")
                    reset_hdr = exc.headers.get("X-RateLimit-Reset")
                    if retry_after and retry_after.isdigit():
                        wait = float(retry_after) + 2.0
                    elif reset_hdr and reset_hdr.isdigit():
                        wait = max(5.0, float(reset_hdr) - time.time() + 2.0)
                    else:
                        wait = min(65.0, 15.0 * attempt)
                    print(
                        f"  [anilist] HTTP 429 (attempt {attempt}/{self.max_retries}); sleeping {wait:.1f}s...",
                        flush=True,
                    )
                    time.sleep(wait)
                    continue
                if exc.code >= 500 and attempt < self.max_retries:
                    wait = min(30.0, 3.0 * attempt)
                    print(
                        f"  [anilist] HTTP {exc.code} (attempt {attempt}/{self.max_retries}); retrying in {wait:.1f}s...",
                        flush=True,
                    )
                    time.sleep(wait)
                    continue
                raise RuntimeError(f"AniList HTTP {exc.code}: {err_body}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < self.max_retries:
                    wait = min(30.0, 3.0 * attempt)
                    print(
                        f"  [anilist] network error ({exc}); retrying in {wait:.1f}s...",
                        flush=True,
                    )
                    time.sleep(wait)
                    continue
                raise

        raise RuntimeError(f"AniList request failed after {self.max_retries} attempts")


def build_slice_query(start_page: int, batch_pages: int, filter_expr: str) -> str:
    blocks = []
    for idx in range(batch_pages):
        page_num = start_page + idx
        blocks.append(
            f"p{idx}: Page(page: {page_num}, perPage: 50) {{\n"
            f"  pageInfo {{ hasNextPage }}\n"
            f"  media(type: ANIME, format_in: [TV, TV_SHORT, MOVIE, SPECIAL, OVA, ONA], {filter_expr}, sort: ID) {{\n"
            f"    {MEDIA_FIELDS}\n"
            f"  }}\n"
            f"}}"
        )
    return "query {\n" + "\n".join(blocks) + "\n}"


def fetch_slice(
    client: AniListClient,
    slice_name: str,
    filter_expr: str,
    dest: Path,
    *,
    batch_pages: int = 3,
) -> list[dict[str, Any]]:
    items_by_id: dict[int, dict[str, Any]] = {}
    page = 1
    while True:
        # Respect AniList's 5000-entry (100-page at perPage=50) max page depth
        remaining_depth = 100 - page + 1
        if remaining_depth <= 0:
            print(f"  [anilist] WARNING: slice {slice_name} reached 100-page API depth cap!", flush=True)
            break
        n_pages = min(batch_pages, remaining_depth)
        gql = build_slice_query(page, n_pages, filter_expr)
        data = client.query(gql)
        done = False
        for idx in range(n_pages):
            block = data.get(f"p{idx}") or {}
            media_list = block.get("media") or []
            for m in media_list:
                if isinstance(m, dict) and m.get("id") is not None:
                    items_by_id[int(m["id"])] = m
            has_next = bool((block.get("pageInfo") or {}).get("hasNextPage"))
            if not has_next or not media_list:
                done = True
                break
        if done:
            break
        page += n_pages

    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".jsonl.part")
    items = list(items_by_id.values())
    with tmp.open("w", encoding="utf-8") as f:
        for item in items:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
    tmp.replace(dest)
    print(f"  [anilist] slice {slice_name}: {len(items)} anime cached -> {dest}", flush=True)
    return items


def load_or_fetch_catalog(
    client: AniListClient,
    cache_dir: Path,
    *,
    year_from: int = 2017,
    year_to: int = 2028,
    batch_pages: int = 3,
    refresh: bool = False,
    offline: bool = False,
) -> list[dict[str, Any]]:
    slices_dir = cache_dir / "slices"
    slice_specs: list[tuple[str, str]] = [
        (
            f"year_{y}",
            f"startDate_greater: {(y - 1) * 10000 + 1231}, startDate_lesser: {(y + 1) * 10000 + 101}",
        )
        for y in range(year_from, year_to + 1)
    ]
    slice_specs.append(("status_tba", "status: NOT_YET_RELEASED"))

    merged: dict[int, dict[str, Any]] = {}
    for slice_name, filter_expr in slice_specs:
        slice_file = slices_dir / f"{slice_name}.jsonl"
        if slice_file.exists() and not refresh:
            with slice_file.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    obj = json.loads(line)
                    merged[int(obj["id"])] = obj
            continue
        if offline:
            print(f"  [anilist] offline mode: skipping missing slice {slice_name}", flush=True)
            continue
        fetched = fetch_slice(client, slice_name, filter_expr, slice_file, batch_pages=batch_pages)
        for obj in fetched:
            merged[int(obj["id"])] = obj

    # Also merge any previously cached search fallback items
    search_cache_path = cache_dir / "search_cache.json"
    if search_cache_path.exists() and not refresh:
        try:
            sc = json.loads(search_cache_path.read_text(encoding="utf-8"))
            for media_list in sc.values():
                for obj in media_list or []:
                    if isinstance(obj, dict) and obj.get("id") is not None:
                        merged.setdefault(int(obj["id"]), obj)
        except Exception:
            pass

    return list(merged.values())


def search_unmatched_titles(
    client: AniListClient,
    queries: list[str],
    cache_dir: Path,
    *,
    batch_size: int = 5,
    refresh: bool = False,
) -> list[dict[str, Any]]:
    cache_path = cache_dir / "search_cache.json"
    cache: dict[str, list[dict[str, Any]]] = {}
    if cache_path.exists() and not refresh:
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            cache = {}

    unique_queries = list(dict.fromkeys(q.strip() for q in queries if q and q.strip()))
    pending = [q for q in unique_queries if q not in cache]
    if pending:
        print(f"  [anilist] searching {len(pending)} unmatched titles in batches of {batch_size}...", flush=True)
        for offset in range(0, len(pending), batch_size):
            batch = pending[offset : offset + batch_size]
            var_defs = ", ".join(f"$s{i}: String" for i in range(len(batch)))
            blocks = [
                f"q{i}: Page(perPage: 5) {{\n"
                f"  media(search: $s{i}, type: ANIME) {{\n"
                f"    {MEDIA_FIELDS}\n"
                f"  }}\n"
                f"}}"
                for i in range(len(batch))
            ]
            gql = f"query ({var_defs}) {{\n" + "\n".join(blocks) + "\n}"
            variables = {f"s{i}": q for i, q in enumerate(batch)}
            data = client.query(gql, variables)
            for i, q in enumerate(batch):
                cache[q] = (data.get(f"q{i}") or {}).get("media") or []

            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache_path.with_suffix(".json.part")
            tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            tmp.replace(cache_path)

    found: dict[int, dict[str, Any]] = {}
    for q in unique_queries:
        for obj in cache.get(q) or []:
            if isinstance(obj, dict) and obj.get("id") is not None:
                found[int(obj["id"])] = obj
    return list(found.values())


def build_anilist_index(
    media_list: list[dict[str, Any]],
) -> tuple[
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
    dict[str, list[dict[str, Any]]],
    list[tuple[str, int]],
    list[tuple[str, int]],
]:
    native_idx: dict[str, list[dict[str, Any]]] = {}
    latin_idx: dict[str, list[dict[str, Any]]] = {}
    alias_idx: dict[str, list[dict[str, Any]]] = {}
    head_idx: dict[str, list[dict[str, Any]]] = {}
    native_norm_list: list[tuple[str, int]] = []
    latin_norm_list: list[tuple[str, int]] = []

    for i, m in enumerate(media_list):
        titles = m.get("title") or {}
        native = (titles.get("native") or "").strip()
        romaji = (titles.get("romaji") or "").strip()
        english = (titles.get("english") or "").strip()

        if native:
            for key in {
                norm_title(native),
                loose_title(native),
                norm_title(native).replace("第", ""),
                katamod_title(native),
                season_norm_title(native),
            }:
                if key:
                    native_idx.setdefault(key, []).append(m)
            hk = main_head_key(native)
            if hk:
                head_idx.setdefault(hk, []).append(m)
            sn = season_norm_title(native)
            if sn:
                native_norm_list.append((sn, i))

        for lat in (english, romaji):
            if not lat:
                continue
            for key in {norm_title(lat), loose_title(lat), season_norm_title(lat)}:
                if key:
                    latin_idx.setdefault(key, []).append(m)
            sl = season_norm_title(lat)
            if sl:
                latin_norm_list.append((sl, i))

        for syn in m.get("synonyms") or []:
            if not syn:
                continue
            for key in {
                norm_title(syn),
                loose_title(syn),
                katamod_title(syn),
                season_norm_title(syn),
            }:
                if key:
                    alias_idx.setdefault(key, []).append(m)

    native_norm_list.sort(key=lambda item: item[0])
    latin_norm_list.sort(key=lambda item: item[0])
    return native_idx, latin_idx, alias_idx, head_idx, native_norm_list, latin_norm_list


def _is_mostly_ascii(text: str) -> bool:
    stripped = re.sub(r"\s+", "", text or "")
    if not stripped:
        return False
    ascii_chars = sum(1 for ch in stripped if ord(ch) < 128)
    return ascii_chars / len(stripped) >= 0.75


def find_anilist_candidates(
    db_title: str,
    db_title_chi: str | None,
    db_title_eng: str | None,
    media_list: list[dict[str, Any]],
    native_idx: dict[str, list[dict[str, Any]]],
    latin_idx: dict[str, list[dict[str, Any]]],
    alias_idx: dict[str, list[dict[str, Any]]],
    head_idx: dict[str, list[dict[str, Any]]],
    native_norm_list: list[tuple[str, int]],
    latin_norm_list: list[tuple[str, int]],
) -> list[tuple[dict[str, Any], str]]:
    cands: dict[int, tuple[dict[str, Any], str]] = {}

    # 1. Primary Japanese/native title exact matches
    primary_keys = [
        norm_title(db_title),
        loose_title(db_title),
        norm_title(db_title).replace("第", ""),
        katamod_title(db_title),
        season_norm_title(db_title),
    ]
    for k in primary_keys:
        if not k:
            continue
        for m in native_idx.get(k, []):
            cands.setdefault(int(m["id"]), (m, "exact"))
        if len(cands) >= 8:
            break

    # 2. Check DB title against AniList english/romaji/synonyms, and DB title_eng against all
    if not cands:
        for k in (norm_title(db_title), loose_title(db_title), season_norm_title(db_title)):
            if not k:
                continue
            for m in latin_idx.get(k, []):
                cands.setdefault(int(m["id"]), (m, "exact-latin"))
            for m in alias_idx.get(k, []):
                cands.setdefault(int(m["id"]), (m, "alias"))

    if not cands and db_title_eng:
        for k in (norm_title(db_title_eng), loose_title(db_title_eng), season_norm_title(db_title_eng)):
            if not k:
                continue
            for m in latin_idx.get(k, []):
                cands.setdefault(int(m["id"]), (m, "exact-eng"))
            for m in native_idx.get(k, []):
                cands.setdefault(int(m["id"]), (m, "exact-eng"))
            for m in alias_idx.get(k, []):
                cands.setdefault(int(m["id"]), (m, "alias-eng"))

    if not cands and db_title_chi:
        for k in (norm_title(db_title_chi), loose_title(db_title_chi), season_norm_title(db_title_chi)):
            if not k:
                continue
            for m in alias_idx.get(k, []):
                cands.setdefault(int(m["id"]), (m, "alias-chi"))

    # 3. Prefix stem + season tag
    if not cands:
        hk = main_head_key(db_title)
        if hk:
            for m in head_idx.get(hk, []):
                cands.setdefault(int(m["id"]), (m, "prefix"))

    # 4. Fuzzy fallback
    if not cands:
        target = season_norm_title(db_title)
        search_lists = [native_norm_list]
        if _is_mostly_ascii(db_title):
            search_lists.append(latin_norm_list)
        scored: dict[int, tuple[float, dict[str, Any]]] = {}
        if len(target) >= 3:
            for norm_list in search_lists:
                for nl, i in norm_list:
                    if not nl or abs(len(nl) - len(target)) > 12:
                        continue
                    sm = difflib.SequenceMatcher(None, target, nl)
                    if sm.real_quick_ratio() < 0.62 or sm.quick_ratio() < 0.62:
                        continue
                    ratio = sm.ratio()
                    if ratio >= 0.62:
                        m = media_list[i]
                        mid = int(m["id"])
                        prev = scored.get(mid)
                        if prev is None or ratio > prev[0]:
                            scored[mid] = (ratio, m)
        for ratio, m in sorted(scored.values(), key=lambda x: -x[0])[:8]:
            cands.setdefault(int(m["id"]), (m, f"fuzzy{ratio:.2f}"))

    return list(cands.values())[:8]


def rank_anilist_candidate(
    item: tuple[dict[str, Any], str],
    db_title: str,
    db_date: dt.date | None,
    tb_status: str,
    atype: str,
) -> float:
    m, mth = item
    if mth == "exact":
        base = 5.0
    elif mth in ("exact-latin", "exact-eng"):
        base = 4.2
    elif mth in ("alias", "alias-eng", "alias-chi"):
        base = 3.5
    elif mth == "prefix":
        base = 3.0
    else:
        base = float(re.sub(r"^fuzzy", "", mth) or 0.0)

    is_tba_db = db_date is not None and db_date.year >= 2090
    is_excel_corrupt = db_date is not None and db_date.year <= 1910
    al_status = (m.get("status") or "").upper()
    al_date = fuzzy_date_to_approx_date(m.get("startDate"))

    if is_tba_db:
        if al_status == "NOT_YET_RELEASED" or al_date is None:
            date_penalty = 0.0
        elif al_date.year >= 2026:
            date_penalty = 1.5
        else:
            date_penalty = 6.0
    elif is_excel_corrupt or db_date is None:
        date_penalty = 2.0
    elif al_date is not None:
        diff_days = abs((al_date - db_date).days)
        if tb_status == "placeholder-date" and diff_days <= 95:
            date_penalty = diff_days / 40.0
        else:
            date_penalty = min(diff_days, 400) / 10.0
    else:
        date_penalty = 4.0 if db_date.year >= 2026 else 8.0

    want_formats = ATYPE_TO_AL_FORMATS.get((atype or "").upper())
    al_fmt = (m.get("format") or "").upper()
    if want_formats and al_fmt:
        fmt_bonus = 2.0 if al_fmt in want_formats else -2.0
    else:
        fmt_bonus = 0.0

    titles = m.get("title") or {}
    al_title_combined = " ".join(filter(None, [titles.get("native"), titles.get("romaji"), titles.get("english")]))
    db_s, db_p = extract_season_part_tag(db_title)
    al_s, al_p = extract_season_part_tag(al_title_combined)
    if db_s and db_s == al_s:
        season_bonus = 2.0
    elif db_s != al_s:
        season_bonus = -3.0
    else:
        season_bonus = 0.0
    if db_p and db_p == al_p:
        season_bonus += 1.0
    elif db_p and al_p and db_p != al_p:
        season_bonus -= 2.0

    country_bonus = 0.3 if (m.get("countryOfOrigin") or "").upper() == "JP" else 0.0

    return -(base + fmt_bonus + season_bonus + country_bonus - date_penalty)


def audit_rows(
    db_rows: list[tuple[Any, ...]],
    media_list: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    native_idx, latin_idx, alias_idx, head_idx, native_norm_list, latin_norm_list = build_anilist_index(media_list)
    all_rows: list[dict[str, Any]] = []

    for title, chi, eng, tb, atype, site, twi in db_rows:
        chi_s = (chi or "").strip()
        eng_s = (eng or "").strip()
        site_s = (site or "").strip()
        twi_s = (twi or "").strip()
        tb_s = (tb or "").strip() if tb is not None else ""
        atype_u = (atype or "").strip().upper()
        tb_status, dbd = classify_db_time_begin(tb_s)

        row: dict[str, Any] = {
            "db_title": title,
            "old_time_begin": tb_s,
            "atype": atype_u,
            "match": "NONE",
            "anilist_id": "",
            "mal_id": "",
            "al_country": "",
            "al_format": "",
            "al_status": "",
            "al_date": "",
            "al_title_native": "",
            "al_title_romaji": "",
            "al_title_eng": "",
            "db_title_eng": eng_s,
            "title_eng_status": "unmatched",
            "new_title_eng": "",
            "db_official_site": site_s,
            "al_official_site": "",
            "al_site_lang": "",
            "site_status": "unmatched",
            "new_official_site": "",
            "db_official_twi": twi_s,
            "al_official_twi": "",
            "al_twi_lang": "",
            "twi_status": "unmatched",
            "new_official_twi": "",
            "flags": "",
            "alts": "",
        }

        cands = find_anilist_candidates(
            title,
            chi_s or None,
            eng_s or None,
            media_list,
            native_idx,
            latin_idx,
            alias_idx,
            head_idx,
            native_norm_list,
            latin_norm_list,
        )
        cands.sort(key=lambda item: rank_anilist_candidate(item, title, dbd, tb_status, atype_u))

        if not cands:
            row["flags"] = "match:NONE"
            all_rows.append(row)
            continue

        m, mth = cands[0]
        titles = m.get("title") or {}
        al_native = (titles.get("native") or "").strip()
        al_romaji = (titles.get("romaji") or "").strip()
        al_eng = (titles.get("english") or "").strip()
        al_country = (m.get("countryOfOrigin") or "").strip()
        al_format = (m.get("format") or "").strip()
        al_status = (m.get("status") or "").strip()
        al_date_str = format_fuzzy_date(m.get("startDate"))
        al_approx_date = fuzzy_date_to_approx_date(m.get("startDate"))

        al_site, al_site_lang = extract_official_site(m.get("externalLinks"), al_country)
        al_twi, al_twi_lang = extract_official_twitter(m.get("externalLinks"), al_country)

        eng_status, new_eng = compare_title_eng(title, chi_s, eng_s, al_eng, al_romaji)
        site_status, new_site = compare_official_site(site_s, al_site, al_site_lang, al_country)
        twi_status, new_twi = compare_official_twi(twi_s, al_twi, al_twi_lang, al_country)

        flags: list[str] = []
        if mth.startswith("fuzzy") or mth == "prefix":
            flags.append(f"match:{mth}")
        want_formats = ATYPE_TO_AL_FORMATS.get(atype_u)
        if want_formats and al_format and al_format not in want_formats:
            flags.append(f"format-mismatch:db={atype_u},al={al_format}")
        if dbd and 1910 < dbd.year < 2090 and al_approx_date:
            gap_days = abs((al_approx_date - dbd).days)
            if gap_days > 180:
                flags.append(f"date-gap:{gap_days}d(db={dbd.isoformat()},al={al_date_str})")
        if eng_status in ("diff", "romaji_instead_of_eng", "dup_of_ja"):
            flags.append(f"eng:{eng_status}")
        if site_status in ("diff_domain", "same_domain_diff_path", "invalid_in_db", "non_jp_only"):
            flags.append(f"site:{site_status}")
        if twi_status in ("diff_handle", "invalid_in_db", "non_jp_only"):
            flags.append(f"twi:{twi_status}")

        alts_str = " | ".join(
            f"al#{c[0]['id']}/mal#{c[0].get('idMal') or ''} "
            f"{(c[0].get('title') or {}).get('native') or (c[0].get('title') or {}).get('romaji') or ''}"
            f"({format_fuzzy_date(c[0].get('startDate'))})"
            for c in cands[1:5]
        )

        row.update(
            match=mth,
            anilist_id=str(m["id"]),
            mal_id=str(m["idMal"]) if m.get("idMal") is not None else "",
            al_country=al_country,
            al_format=al_format,
            al_status=al_status,
            al_date=al_date_str,
            al_title_native=al_native,
            al_title_romaji=al_romaji,
            al_title_eng=al_eng,
            title_eng_status=eng_status,
            new_title_eng=new_eng,
            al_official_site=al_site,
            al_site_lang=al_site_lang,
            site_status=site_status,
            new_official_site=new_site,
            al_official_twi=al_twi,
            al_twi_lang=al_twi_lang,
            twi_status=twi_status,
            new_official_twi=new_twi,
            flags="; ".join(flags),
            alts=alts_str,
        )
        all_rows.append(row)

    # Mark duplicate anilist_id collisions across DB rows
    cnt_al = Counter(r["anilist_id"] for r in all_rows if r["anilist_id"])
    for r in all_rows:
        aid = r["anilist_id"]
        if aid and cnt_al[aid] > 1:
            dup_flag = f"dup-anilist-id:#{aid}x{cnt_al[aid]}"
            r["flags"] = f"{r['flags']}; {dup_flag}" if r["flags"] else dup_flag

    issue_statuses = {
        "missing_in_db",
        "diff",
        "romaji_instead_of_eng",
        "dup_of_ja",
        "same_domain_diff_path",
        "diff_domain",
        "diff_handle",
        "invalid_in_db",
        "non_jp_only",
    }
    issues_rows: list[dict[str, Any]] = []
    high_conf_rows: list[dict[str, Any]] = []

    for r in all_rows:
        has_issue = (
            bool(r["flags"])
            or r["title_eng_status"] in issue_statuses
            or r["site_status"] in issue_statuses
            or r["twi_status"] in issue_statuses
        )
        if has_issue:
            issues_rows.append(r)

        is_exact_match = r["match"] in ("exact", "exact-latin", "exact-eng", "alias", "alias-eng")
        flags_text = r["flags"]
        has_blocking_flag = any(
            tok in flags_text
            for tok in ("format-mismatch:", "date-gap:", "dup-anilist-id:", "match:")
        )
        # Only fill currently-empty columns in the high-confidence plan (ignore invalid_in_db replacements)
        fill_eng = r["new_title_eng"] if r["title_eng_status"] == "missing_in_db" else ""
        fill_site = r["new_official_site"] if r["site_status"] == "missing_in_db" else ""
        fill_twi = r["new_official_twi"] if r["twi_status"] == "missing_in_db" else ""
        if is_exact_match and not has_blocking_flag and (fill_eng or fill_site or fill_twi):
            high_conf_rows.append(
                {
                    "db_title": r["db_title"],
                    "old_time_begin": r["old_time_begin"],
                    "atype": r["atype"],
                    "match": r["match"],
                    "anilist_id": r["anilist_id"],
                    "mal_id": r["mal_id"],
                    "al_title_native": r["al_title_native"],
                    "al_date": r["al_date"],
                    "new_title_eng": fill_eng,
                    "new_official_site": fill_site,
                    "new_official_twi": fill_twi,
                    "flags": r["flags"],
                }
            )

    return all_rows, issues_rows, high_conf_rows


def write_tsv(path: Path, fieldnames: list[str], rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, delimiter="\t", fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def print_summary(
    all_rows: list[dict[str, Any]],
    issues_rows: list[dict[str, Any]],
    high_conf_rows: list[dict[str, Any]],
    out_all: Path,
    out_issues: Path,
    out_high_conf: Path,
) -> None:
    match_cnt = Counter(
        "fuzzy" if r["match"].startswith("fuzzy") else r["match"] for r in all_rows
    )
    eng_cnt = Counter(r["title_eng_status"] for r in all_rows)
    site_cnt = Counter(r["site_status"] for r in all_rows)
    twi_cnt = Counter(r["twi_status"] for r in all_rows)

    print(f"\n=== AniList Audit Summary (total DB rows: {len(all_rows)}) ===")
    print("Match breakdown:    ", dict(match_cnt.most_common()))
    print("title_eng status:   ", dict(eng_cnt.most_common()))
    print("official_site status:", dict(site_cnt.most_common()))
    print("official_twi status:", dict(twi_cnt.most_common()))
    print(
        f"High-conf empty fills: {len(high_conf_rows)} rows "
        f"(eng={sum(1 for r in high_conf_rows if r['new_title_eng'])}, "
        f"site={sum(1 for r in high_conf_rows if r['new_official_site'])}, "
        f"twi={sum(1 for r in high_conf_rows if r['new_official_twi'])})"
    )
    print(f"Reports written:")
    print(f"  All rows   -> {out_all} ({len(all_rows)} rows)")
    print(f"  Issues     -> {out_issues} ({len(issues_rows)} rows)")
    print(f"  High-conf  -> {out_high_conf} ({len(high_conf_rows)} rows)")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Batch-fetch AniList metadata and validate anime_list title_eng, official_site, and official_twi."
    )
    parser.add_argument("--env", type=Path, default=Path("env.txt"), help="DB config file (fallback when PG* unset)")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="Local cache dir for AniList JSONL")
    parser.add_argument("--year-from", type=int, default=2017, help="First release year slice to fetch (inclusive)")
    parser.add_argument("--year-to", type=int, default=2028, help="Last release year slice to fetch (inclusive)")
    parser.add_argument("--batch-pages", type=int, default=3, help="AniList pages (50 items each) per GraphQL request")
    parser.add_argument("--time-from", type=str, default=None, help="Optional DB filter: time_begin >= YYYY-MM-DD")
    parser.add_argument("--time-to", type=str, default=None, help="Optional DB filter: time_begin < YYYY-MM-DD")
    parser.add_argument("--refresh", action="store_true", help="Ignore cache and re-fetch slices from AniList")
    parser.add_argument("--offline", action="store_true", help="Use cached AniList files only; make no HTTP requests")
    parser.add_argument(
        "--no-search-unmatched",
        action="store_true",
        help="Skip batched GraphQL search fallback for rows unmatched by cached slices",
    )
    parser.add_argument("--out-all", type=Path, default=Path("work/anilist_audit_all.tsv"))
    parser.add_argument("--out-issues", type=Path, default=Path("work/anilist_audit_issues.tsv"))
    parser.add_argument("--out-high-conf", type=Path, default=Path("work/anilist_fill_high_conf.tsv"))
    args = parser.parse_args()

    # 1. Read anime_list (read-only)
    sql = """
        SELECT title, title_chi, title_eng, time_begin, atype, official_site, official_twi
        FROM anime_list
    """
    clauses: list[str] = []
    params: list[Any] = []
    if args.time_from:
        clauses.append("time_begin >= %s")
        params.append(args.time_from)
    if args.time_to:
        clauses.append("time_begin < %s")
        params.append(args.time_to)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY time_begin ASC NULLS LAST, title ASC"

    with connect_db(args.env, read_only=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            db_rows = cur.fetchall()
    print(f"Loaded {len(db_rows)} rows from anime_list (read-only).", flush=True)

    # 2. Load or fetch AniList catalog slices
    client = AniListClient()
    media_list = load_or_fetch_catalog(
        client,
        args.cache_dir,
        year_from=args.year_from,
        year_to=args.year_to,
        batch_pages=args.batch_pages,
        refresh=args.refresh,
        offline=args.offline,
    )
    print(f"AniList catalog loaded: {len(media_list)} unique anime.", flush=True)

    # 3. Initial audit pass
    all_rows, issues_rows, high_conf_rows = audit_rows(db_rows, media_list)

    # 4. Optional batched search pass for unmatched rows (e.g., pre-2017 classics / spelling variants)
    if not args.offline and not args.no_search_unmatched:
        unmatched_queries: list[str] = []
        row_by_key = {(r[0], (r[3] or "").strip()): r for r in db_rows}
        for r in all_rows:
            if r["match"] == "NONE":
                unmatched_queries.append(r["db_title"])
                db_rec = row_by_key.get((r["db_title"], r["old_time_begin"]))
                if db_rec and db_rec[2] and db_rec[2].strip():
                    unmatched_queries.append(db_rec[2].strip())
        if unmatched_queries:
            extra = search_unmatched_titles(
                client,
                unmatched_queries,
                args.cache_dir,
                batch_size=5,
                refresh=args.refresh,
            )
            if extra:
                merged = {int(m["id"]): m for m in media_list}
                before = len(merged)
                for m in extra:
                    merged[int(m["id"])] = m
                if len(merged) > before:
                    print(
                        f"Search fallback added {len(merged) - before} new AniList entries; re-running match...",
                        flush=True,
                    )
                    media_list = list(merged.values())
                    all_rows, issues_rows, high_conf_rows = audit_rows(db_rows, media_list)

    # 5. Write TSV reports
    write_tsv(args.out_all, AUDIT_FIELDS, all_rows)
    write_tsv(args.out_issues, AUDIT_FIELDS, issues_rows)
    write_tsv(args.out_high_conf, HIGH_CONF_FIELDS, high_conf_rows)

    print(f"Total AniList API requests made this run: {client.request_count}", flush=True)
    print_summary(all_rows, issues_rows, high_conf_rows, args.out_all, args.out_issues, args.out_high_conf)


if __name__ == "__main__":
    main()
