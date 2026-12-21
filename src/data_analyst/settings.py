"""Runtime settings from the environment. Secrets can also come from ``<NAME>_FILE``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from teamcore import secret

from .database import Database, connect


def _env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def open_database(env: Mapping[str, str] | None = None) -> Database:
    """``ANALYST_DATABASE_URL`` (a read-only Postgres role), else the SQLite file ``ANALYST_DB``."""
    env = _env(env)
    target = secret("ANALYST_DATABASE_URL", env) or env.get("ANALYST_DB", "var/demo.db")
    options: dict[str, object] = {
        "max_rows": int(env.get("ANALYST_MAX_ROWS", "5000")),
        "timeout": float(env.get("ANALYST_QUERY_TIMEOUT", "10")),
    }
    if target.startswith(("postgres://", "postgresql://", "postgresql+psycopg://")):
        options["schema"] = env.get("ANALYST_SCHEMA", "public")
        options["allow_writable_role"] = env.get("ANALYST_ALLOW_WRITABLE_ROLE") == "1"
    return connect(target, **options)


def state_database(env: Mapping[str, str] | None = None) -> str:
    """Where the API keeps its own state (rate limits): never the database being analysed."""
    env = _env(env)
    url = secret("DATABASE_URL", env)
    if url:
        return url
    path = Path(env.get("ANALYST_STATE_DB", "var/analyst-state.db"))
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)
