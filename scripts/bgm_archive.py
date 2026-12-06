#!/usr/bin/env python3
"""Fetch and cache subject.jsonlines from https://github.com/bangumi/Archive."""

from __future__ import annotations

import argparse
import hashlib
import json
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

LATEST_JSON_URL = "https://raw.githubusercontent.com/bangumi/Archive/master/aux/latest.json"
DEFAULT_CACHE_DIR = Path(".cache/bgm-archive")
USER_AGENT = "bgm-list-archive-fetcher/1.0"


def fetch_latest_metadata(url: str = LATEST_JSON_URL, timeout: int = 20) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def download_file(url: str, dest: Path, expected_sha256: str | None = None, timeout: int = 60) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    hasher = hashlib.sha256()
    downloaded = 0

    with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open("wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        next_report = 50 * 1024 * 1024
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)
            hasher.update(chunk)
            downloaded += len(chunk)
            if downloaded >= next_report:
                mb = downloaded / (1024 * 1024)
                if total:
                    pct = downloaded * 100.0 / total
                    print(f"  downloaded {mb:.0f} / {total / (1024 * 1024):.0f} MB ({pct:.1f}%)", flush=True)
                else:
                    print(f"  downloaded {mb:.0f} MB", flush=True)
                next_report += 50 * 1024 * 1024

    if expected_sha256:
        actual = hasher.hexdigest().lower()
        want = expected_sha256.removeprefix("sha256:").lower()
        if actual != want:
            tmp.unlink(missing_ok=True)
            raise ValueError(f"SHA-256 mismatch for {dest.name}: got {actual}, expected {want}")

    tmp.replace(dest)


def extract_subject_jsonlines(zip_path: Path, target_file: Path) -> Path:
    target_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = target_file.with_suffix(".jsonlines.part")
    with zipfile.ZipFile(zip_path, "r") as zf:
        member = next(
            (name for name in zf.namelist() if Path(name).name == "subject.jsonlines"),
            None,
        )
        if not member:
            raise FileNotFoundError(f"subject.jsonlines not found inside {zip_path}")
        with zf.open(member, "r") as src, tmp.open("wb") as dst:
            while True:
                chunk = src.read(1024 * 1024)
                if not chunk:
                    break
                dst.write(chunk)
    tmp.replace(target_file)
    return target_file


def resolve_subject_jsonlines(
    dump_path: Path | None = None,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    keep_zip: bool = False,
    refresh: bool = False,
) -> Path:
    """Return path to subject.jsonlines, downloading latest Bangumi Archive if needed."""
    if dump_path is not None:
        candidate = dump_path / "subject.jsonlines" if dump_path.is_dir() else dump_path
        if not candidate.exists():
            raise FileNotFoundError(f"subject.jsonlines not found at {candidate}")
        return candidate

    meta = fetch_latest_metadata()
    name = str(meta["name"])
    stem = name[:-4] if name.endswith(".zip") else name
    download_url = str(meta["browser_download_url"])
    digest = meta.get("digest")

    dump_dir = cache_dir / stem
    subject_file = dump_dir / "subject.jsonlines"
    if subject_file.exists() and not refresh:
        print(f"Using cached Bangumi Archive: {subject_file}")
        return subject_file

    zip_path = cache_dir / name
    if not zip_path.exists() or refresh:
        size_mb = int(meta.get("size") or 0) / (1024 * 1024)
        print(f"Downloading {name} ({size_mb:.1f} MB) from Bangumi Archive...", flush=True)
        download_file(download_url, zip_path, expected_sha256=digest)

    print(f"Extracting subject.jsonlines -> {subject_file}", flush=True)
    extract_subject_jsonlines(zip_path, subject_file)

    if not keep_zip:
        zip_path.unlink(missing_ok=True)

    return subject_file


def main() -> None:
    parser = argparse.ArgumentParser(description="Download latest Bangumi Archive subject.jsonlines.")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--keep-zip", action="store_true", help="Keep downloaded archive zip file")
    parser.add_argument("--refresh", action="store_true", help="Re-download even if cached")
    args = parser.parse_args()
    path = resolve_subject_jsonlines(cache_dir=args.cache_dir, keep_zip=args.keep_zip, refresh=args.refresh)
    print(f"Ready: {path}")


if __name__ == "__main__":
    main()
