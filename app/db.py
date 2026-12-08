"""
Database access layer — deliberately uses raw sqlite3 + hand-written
SQL (no ORM) so joins, aggregates, and query design are explicit and
reviewable, per the "SQL & Database Concepts" requirement.
"""

import os
import random
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sku TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 0,
    reorder_threshold INTEGER NOT NULL DEFAULT 5,
    unit_price REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    order_type TEXT NOT NULL CHECK (order_type IN ('sale', 'restock')),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    FOREIGN KEY (item_id) REFERENCES items(id)
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    description TEXT,
    priority INTEGER NOT NULL DEFAULT 3,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'in-progress', 'closed')),
    related_item_id INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    completed_at TEXT,
    FOREIGN KEY (related_item_id) REFERENCES items(id)
);

CREATE INDEX IF NOT EXISTS idx_orders_item_id ON orders(item_id);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_items_sku ON items(sku);
"""

# sku, name, category, quantity, reorder_threshold, unit_price, avg daily sales
DEMO_ITEMS = [
    ("LAP-001", "Laptop Stand", "Accessories", 4, 10, 1499.0, 3),
    ("USB-014", "USB-C Cable 1m", "Accessories", 8, 20, 299.0, 5),
    ("MON-007", "Monitor 24 inch", "Electronics", 3, 5, 8999.0, 1),
    ("KEY-021", "Mechanical Keyboard", "Electronics", 42, 10, 3499.0, 2),
    ("MOU-033", "Wireless Mouse", "Electronics", 55, 15, 799.0, 3),
    ("HDM-005", "HDMI Cable 2m", "Accessories", 70, 20, 349.0, 4),
    ("WEB-012", "Webcam HD", "Electronics", 25, 8, 2199.0, 2),
    ("CHR-002", "Office Chair", "Furniture", 18, 5, 6999.0, 1),
    ("DSK-009", "Standing Desk", "Furniture", 9, 3, 15999.0, 1),
    ("NTB-040", "Notebook Pack of 5", "Stationery", 120, 30, 249.0, 6),
    ("PEN-050", "Gel Pen Box", "Stationery", 90, 25, 199.0, 5),
    ("HDP-018", "Headphones", "Electronics", 33, 10, 1899.0, 2),
]

# title, description, priority, status, related sku
DEMO_TASKS = [
    ("Restock Laptop Stand", "Stock is below the reorder level", 5, "open", "LAP-001"),
    ("Restock USB-C Cable 1m", "Stock is below the reorder level", 4, "open", "USB-014"),
    ("Restock Monitor 24 inch", "Stock is below the reorder level", 5, "in-progress", "MON-007"),
    ("Count shelf B stock", "Monthly stock count for shelf B", 2, "open", None),
    ("Update supplier price list", "New prices from the supplier", 3, "closed", None),
]


def seed_demo_data(conn: sqlite3.Connection) -> None:
    """Fill an empty database with demo items, orders and tasks."""
    if conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] > 0:
        return

    rng = random.Random(42)
    now = datetime.now()

    def ts(days_ago: int) -> str:
        return (now - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")

    ids = {}
    for sku, name, category, qty, threshold, price, rate in DEMO_ITEMS:
        cur = conn.execute(
            """INSERT INTO items (sku, name, category, quantity, reorder_threshold, unit_price)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (sku, name, category, qty, threshold, price),
        )
        item_id = cur.lastrowid
        ids[sku] = item_id
        conn.execute(
            "INSERT INTO orders (item_id, quantity, order_type, created_at) VALUES (?, ?, 'restock', ?)",
            (item_id, 60, ts(20)),
        )
        for days_ago in range(14, 0, -1):
            units = max(1, rate + rng.randint(-1, 2))
            conn.execute(
                "INSERT INTO orders (item_id, quantity, order_type, created_at) VALUES (?, ?, 'sale', ?)",
                (item_id, units, ts(days_ago)),
            )

    for title, description, priority, status, sku in DEMO_TASKS:
        conn.execute(
            """INSERT INTO tasks (title, description, priority, status, related_item_id)
               VALUES (?, ?, ?, ?, ?)""",
            (title, description, priority, status, ids.get(sku)),
        )
    conn.commit()


def get_db_path_default() -> str:
    return current_app.config["DATABASE"]


def init_db(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    conn.commit()
    if os.environ.get("SEED_DEMO") == "1":
        seed_demo_data(conn)
    conn.close()


def get_conn(db_path: str | None = None) -> sqlite3.Connection:
    """Return a request-scoped connection (cached on flask.g)."""
    if "db_conn" not in g:
        path = db_path or get_db_path_default()
        g.db_conn = sqlite3.connect(path)
        g.db_conn.row_factory = sqlite3.Row
        g.db_conn.execute("PRAGMA foreign_keys = ON")
    return g.db_conn


def close_conn(e=None) -> None:
    conn = g.pop("db_conn", None)
    if conn is not None:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection):
    """Simple transaction context manager for multi-statement writes."""
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


# ---------------------------------------------------------------------------
# Reporting queries — raw SQL joins/aggregates, the parts an ORM usually hides
# ---------------------------------------------------------------------------

LOW_STOCK_QUERY = """
SELECT id, sku, name, category, quantity, reorder_threshold
FROM items
WHERE quantity <= reorder_threshold
ORDER BY (reorder_threshold - quantity) DESC;
"""

SALES_TREND_QUERY = """
SELECT
    i.category,
    strftime('%Y-%m-%d', o.created_at) AS order_date,
    SUM(o.quantity) AS units_sold,
    SUM(o.quantity * i.unit_price) AS revenue
FROM orders o
JOIN items i ON i.id = o.item_id
WHERE o.order_type = 'sale'
GROUP BY i.category, order_date
ORDER BY order_date DESC;
"""

ITEM_USAGE_HISTORY_QUERY = """
SELECT
    strftime('%Y-%m-%d', created_at) AS order_date,
    SUM(quantity) AS units
FROM orders
WHERE item_id = ? AND order_type = 'sale'
GROUP BY order_date
ORDER BY order_date ASC;
"""

TASK_LOAD_BY_STATUS_QUERY = """
SELECT status, COUNT(*) AS count
FROM tasks
GROUP BY status;
"""
