"""A small, deterministic e-commerce database for demos, tests and evals, in SQLite or Postgres.

The same seed gives the same rows in both, so a question has the same answer on either.
"""

from __future__ import annotations

import random
import re
import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any

REGIONS = ["North", "South", "East", "West"]
CATEGORIES = {"Apparel": (20, 80), "Home": (15, 120), "Outdoor": (40, 250), "Books": (8, 30)}

SCHEMA = [
    """CREATE TABLE customers (id INTEGER PRIMARY KEY, region TEXT NOT NULL,
                               signup_date TEXT NOT NULL, plan TEXT NOT NULL)""",
    """CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                              category TEXT NOT NULL, price REAL NOT NULL)""",
    """CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL
                            REFERENCES customers(id), order_date TEXT NOT NULL,
                            total REAL NOT NULL, channel TEXT NOT NULL)""",
    """CREATE TABLE order_items (id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL
                                 REFERENCES orders(id), product_id INTEGER NOT NULL
                                 REFERENCES products(id), quantity INTEGER NOT NULL)""",
]


def demo_rows(seed: int = 7) -> dict[str, list[tuple[Any, ...]]]:
    rng = random.Random(seed)  # noqa: S311 - demo data, not security
    rows: dict[str, list[tuple[Any, ...]]] = {
        "customers": [],
        "products": [],
        "orders": [],
        "order_items": [],
    }
    for cid in range(1, 401):
        signup = date(2025, 1, 1) + timedelta(days=rng.randrange(365))
        plan = "member" if rng.random() < 0.35 else "guest"
        rows["customers"].append((cid, rng.choice(REGIONS), signup.isoformat(), plan))
    pid = 0
    prices: dict[int, float] = {}
    for category, (low, high) in CATEGORIES.items():
        for n in range(1, 6):
            pid += 1
            prices[pid] = round(rng.uniform(low, high), 2)
            rows["products"].append((pid, f"{category} item {n}", category, prices[pid]))
    item_id = 0
    for oid in range(1, 2501):
        customer = rng.randrange(1, 401)
        day = date(2026, 1, 1) + timedelta(days=rng.randrange(330))
        lines = [(rng.randrange(1, pid + 1), rng.randint(1, 3)) for _ in range(rng.randint(1, 4))]
        total = round(sum(prices[p] * q for p, q in lines), 2)
        channel = "mobile" if rng.random() < 0.55 else "web"
        rows["orders"].append((oid, customer, day.isoformat(), total, channel))
        for product, quantity in lines:
            item_id += 1
            rows["order_items"].append((item_id, oid, product, quantity))
    return rows


def build_demo(path: str | Path, seed: int = 7) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    for statement in SCHEMA:
        conn.execute(statement)
    for table, values in demo_rows(seed).items():
        marks = ", ".join("?" * len(values[0]))
        conn.executemany(f"INSERT INTO {table} VALUES ({marks})", values)  # noqa: S608
    conn.commit()
    conn.close()
    return path


def build_demo_postgres(
    url: str, *, schema: str = "public", reader: str | None = None, seed: int = 7
) -> str:
    """Create the demo tables in ``schema`` (replacing them) with an owner's connection.

    With ``reader``, also grant that existing role read access, which is all the analyst needs.
    """
    import psycopg
    from psycopg import sql

    for name in (schema, reader or "x"):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"invalid name {name!r}")
    url = url.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(url) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        for table in ("order_items", "orders", "products", "customers"):
            conn.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))
        for statement in SCHEMA:
            conn.execute(statement.replace("REAL", "DOUBLE PRECISION"))
        with conn.cursor() as cursor:
            for table, values in demo_rows(seed).items():
                marks = sql.SQL(", ").join(sql.Placeholder() * len(values[0]))
                cursor.executemany(
                    sql.SQL("INSERT INTO {} VALUES ({})").format(sql.Identifier(table), marks),
                    values,
                )
        conn.execute("ANALYZE")
        if reader:
            conn.execute(
                sql.SQL("GRANT USAGE ON SCHEMA {} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(reader)
                )
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {}").format(
                    sql.Identifier(schema), sql.Identifier(reader)
                )
            )
    return f"{schema} in {url.rsplit('@', 1)[-1]}"
