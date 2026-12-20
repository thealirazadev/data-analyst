"""A small, deterministic e-commerce database for demos, tests and evals."""

from __future__ import annotations

import random
import sqlite3
from datetime import date, timedelta
from pathlib import Path

REGIONS = ["North", "South", "East", "West"]
CATEGORIES = {"Apparel": (20, 80), "Home": (15, 120), "Outdoor": (40, 250), "Books": (8, 30)}


def build_demo(path: str | Path, seed: int = 7) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    rng = random.Random(seed)  # noqa: S311 - demo data, not security
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE customers (id INTEGER PRIMARY KEY, region TEXT NOT NULL,
                                signup_date TEXT NOT NULL, plan TEXT NOT NULL);
        CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
                               category TEXT NOT NULL, price REAL NOT NULL);
        CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL
                             REFERENCES customers(id), order_date TEXT NOT NULL,
                             total REAL NOT NULL, channel TEXT NOT NULL);
        CREATE TABLE order_items (id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL
                                  REFERENCES orders(id), product_id INTEGER NOT NULL
                                  REFERENCES products(id), quantity INTEGER NOT NULL);
        """
    )
    for cid in range(1, 401):
        signup = date(2025, 1, 1) + timedelta(days=rng.randrange(365))
        plan = "member" if rng.random() < 0.35 else "guest"
        conn.execute(
            "INSERT INTO customers VALUES (?, ?, ?, ?)",
            (cid, rng.choice(REGIONS), signup.isoformat(), plan),
        )
    pid = 0
    prices: dict[int, float] = {}
    for category, (low, high) in CATEGORIES.items():
        for n in range(1, 6):
            pid += 1
            prices[pid] = round(rng.uniform(low, high), 2)
            conn.execute(
                "INSERT INTO products VALUES (?, ?, ?, ?)",
                (pid, f"{category} item {n}", category, prices[pid]),
            )
    item_id = 0
    for oid in range(1, 2501):
        customer = rng.randrange(1, 401)
        day = date(2026, 1, 1) + timedelta(days=rng.randrange(330))
        lines = [(rng.randrange(1, pid + 1), rng.randint(1, 3)) for _ in range(rng.randint(1, 4))]
        total = round(sum(prices[p] * q for p, q in lines), 2)
        channel = "mobile" if rng.random() < 0.55 else "web"
        conn.execute(
            "INSERT INTO orders VALUES (?, ?, ?, ?, ?)",
            (oid, customer, day.isoformat(), total, channel),
        )
        for product, quantity in lines:
            item_id += 1
            conn.execute(
                "INSERT INTO order_items VALUES (?, ?, ?, ?)", (item_id, oid, product, quantity)
            )
    conn.commit()
    conn.close()
    return path
