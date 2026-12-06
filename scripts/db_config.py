"""Shared PostgreSQL connection loader (env vars or local env.txt)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def load_db_config(env_path: Path = Path("env.txt")) -> dict[str, Any]:
    if os.environ.get("PGHOST"):
        return {
            "host": os.environ["PGHOST"],
            "port": int(os.environ.get("PGPORT", "5432")),
            "user": os.environ["PGUSER"],
            "password": os.environ["PGPASSWORD"],
            "dbname": os.environ["PGDATABASE"],
        }

    lines = [
        line.strip().lstrip("\ufeff")
        for line in env_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not lines or ":" not in lines[0]:
        raise ValueError(f"Invalid env file format: {env_path}")

    host, port = lines[0].rsplit(":", 1)
    cfg: dict[str, Any] = {"host": host.strip(), "port": int(port.strip())}
    for line in lines[1:]:
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        cfg[key.strip()] = value.strip()
    return cfg


def connect_db(env_path: Path = Path("env.txt"), *, read_only: bool = True) -> Any:
    import psycopg

    cfg = load_db_config(env_path)
    if read_only:
        return psycopg.connect(**cfg, options="-c default_transaction_read_only=on")
    return psycopg.connect(**cfg)
