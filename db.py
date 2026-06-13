"""SQLite data layer.

On first boot we copy the bundled ``seed.db`` (the user's real ~3 months of
receipts) into the writable working path, so the dashboard looks real
immediately. New entries are written to the working db. On Hugging Face the
working path lives under ``/data`` which persists *only* if persistent storage
is enabled on the Space — otherwise it resets on rebuild and the seed is
re-applied. That trade-off is documented in the README.

Splitting model: every receipt is *paid_by* one person; every item can be
shared between people with per-person weights (``item_shares``). "My share" of
an item is ``line_total * my_weight / sum_of_weights``. Personal budget/category
figures use my share only; balances track who owes whom.
"""
from __future__ import annotations

import shutil
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS receipts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    store         TEXT,
    purchase_date TEXT NOT NULL,
    currency      TEXT NOT NULL DEFAULT 'EUR',
    total         REAL NOT NULL DEFAULT 0,
    paid_by       INTEGER,
    raw_json      TEXT,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id  INTEGER NOT NULL REFERENCES receipts(id) ON DELETE CASCADE,
    name        TEXT NOT NULL,
    qty         REAL NOT NULL DEFAULT 1,
    unit_price  REAL,
    line_total  REAL NOT NULL DEFAULT 0,
    category    TEXT NOT NULL DEFAULT 'other'
);
CREATE TABLE IF NOT EXISTS people (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    name   TEXT NOT NULL UNIQUE,
    is_me  INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS item_shares (
    item_id   INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    person_id INTEGER NOT NULL REFERENCES people(id) ON DELETE CASCADE,
    weight    REAL NOT NULL DEFAULT 1,
    PRIMARY KEY (item_id, person_id)
);
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS category_cache (
    name_norm TEXT PRIMARY KEY,
    category  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_items_receipt ON items(receipt_id);
CREATE INDEX IF NOT EXISTS idx_receipts_date ON receipts(purchase_date);
CREATE INDEX IF NOT EXISTS idx_shares_item ON item_shares(item_id);
"""


@contextmanager
def _connect():
    con = sqlite3.connect(config.DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        yield con
        con.commit()
    finally:
        con.close()


def _column_exists(con, table: str, column: str) -> bool:
    return any(r["name"] == column for r in con.execute(f"PRAGMA table_info({table})"))


def init_db() -> None:
    path = Path(config.DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists() and Path(config.SEED_DB_PATH).exists():
        shutil.copy(config.SEED_DB_PATH, path)
    with _connect() as con:
        con.executescript(_SCHEMA)
        if con.execute("SELECT value FROM settings WHERE key='monthly_budget'").fetchone() is None:
            con.execute("INSERT INTO settings(key, value) VALUES('monthly_budget', '500')")
        # migrate older seed databases that predate splitting
        if not _column_exists(con, "receipts", "paid_by"):
            con.execute("ALTER TABLE receipts ADD COLUMN paid_by INTEGER")
        con.execute("INSERT OR IGNORE INTO people(name, is_me) VALUES('You', 1)")
        me = con.execute("SELECT id FROM people WHERE is_me=1").fetchone()["id"]
        con.execute("UPDATE receipts SET paid_by=? WHERE paid_by IS NULL", (me,))
        # any item without shares becomes fully yours
        con.execute(
            "INSERT OR IGNORE INTO item_shares(item_id, person_id, weight) "
            "SELECT i.id, ?, 1 FROM items i "
            "WHERE NOT EXISTS (SELECT 1 FROM item_shares s WHERE s.item_id=i.id)",
            (me,),
        )


# --- People -----------------------------------------------------------------
def me_id() -> int:
    with _connect() as con:
        return con.execute("SELECT id FROM people WHERE is_me=1").fetchone()["id"]


def list_people() -> list[dict]:
    with _connect() as con:
        rows = con.execute("SELECT id, name, is_me FROM people ORDER BY is_me DESC, name").fetchall()
        return [dict(r) for r in rows]


def add_person(name: str) -> int:
    name = (name or "").strip()
    if not name:
        raise ValueError("Empty name")
    with _connect() as con:
        con.execute("INSERT OR IGNORE INTO people(name, is_me) VALUES(?, 0)", (name,))
        return con.execute("SELECT id FROM people WHERE name=?", (name,)).fetchone()["id"]


def person_name(pid: int) -> str:
    with _connect() as con:
        row = con.execute("SELECT name FROM people WHERE id=?", (pid,)).fetchone()
        return row["name"] if row else "?"


# --- Settings ---------------------------------------------------------------
def get_setting(key: str, default: str | None = None) -> str | None:
    with _connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    with _connect() as con:
        con.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def get_monthly_budget() -> float:
    return float(get_setting("monthly_budget", "500") or 500)


# --- Category cache ---------------------------------------------------------
def cache_get(name_norm: str) -> str | None:
    with _connect() as con:
        row = con.execute(
            "SELECT category FROM category_cache WHERE name_norm=?", (name_norm,)
        ).fetchone()
        return row["category"] if row else None


def cache_put(name_norm: str, category: str) -> None:
    with _connect() as con:
        con.execute(
            "INSERT INTO category_cache(name_norm, category) VALUES(?, ?) "
            "ON CONFLICT(name_norm) DO UPDATE SET category=excluded.category",
            (name_norm, category),
        )


# --- Receipts ---------------------------------------------------------------
def save_receipt(
    *, store: str | None, purchase_date: str, currency: str, total: float,
    items: list[dict], paid_by: int | None = None, raw_json: str | None = None,
) -> int:
    """Persist a receipt.

    Each item dict may carry ``shares``: a {person_id: weight} mapping. Items
    without shares default to fully owned by ``paid_by`` (or you).
    """
    payer = paid_by or me_id()
    with _connect() as con:
        cur = con.execute(
            "INSERT INTO receipts(store, purchase_date, currency, total, paid_by, raw_json, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (store, purchase_date, currency, total, payer, raw_json, datetime.utcnow().isoformat()),
        )
        rid = cur.lastrowid
        for it in items:
            icur = con.execute(
                "INSERT INTO items(receipt_id, name, qty, unit_price, line_total, category) "
                "VALUES(?,?,?,?,?,?)",
                (rid, it["name"], it.get("qty", 1), it.get("unit_price"),
                 it["line_total"], it.get("category", "other")),
            )
            shares = {k: v for k, v in (it.get("shares") or {payer: 1}).items() if v and v > 0}
            if not shares:
                shares = {payer: 1}
            con.executemany(
                "INSERT INTO item_shares(item_id, person_id, weight) VALUES(?,?,?)",
                [(icur.lastrowid, pid, w) for pid, w in shares.items()],
            )
        return rid


# --- Aggregations (all "my share" unless noted) -----------------------------
def _my_amount(alias: str, me: int) -> str:
    tot = f"(SELECT SUM(weight) FROM item_shares WHERE item_id={alias}.id)"
    mine = f"(SELECT weight FROM item_shares WHERE item_id={alias}.id AND person_id={me})"
    return (f"CASE WHEN {tot} IS NULL OR {tot}=0 THEN {alias}.line_total "
            f"ELSE {alias}.line_total * COALESCE({mine},0) / {tot} END")


def _month_bounds(d: date) -> tuple[str, str]:
    start = d.replace(day=1)
    nxt = (start + timedelta(days=32)).replace(day=1)
    return start.isoformat(), nxt.isoformat()


def month_total(d: date | None = None) -> float:
    d = d or date.today()
    start, end = _month_bounds(d)
    me = me_id()
    with _connect() as con:
        row = con.execute(
            f"SELECT COALESCE(SUM({_my_amount('i', me)}),0) AS t "
            "FROM items i JOIN receipts r ON r.id=i.receipt_id "
            "WHERE r.purchase_date >= ? AND r.purchase_date < ?", (start, end),
        ).fetchone()
        return round(float(row["t"]), 2)


def category_totals_month(d: date | None = None) -> dict[str, float]:
    d = d or date.today()
    start, end = _month_bounds(d)
    me = me_id()
    with _connect() as con:
        rows = con.execute(
            f"SELECT i.category AS c, COALESCE(SUM({_my_amount('i', me)}),0) AS t "
            "FROM items i JOIN receipts r ON r.id=i.receipt_id "
            "WHERE r.purchase_date >= ? AND r.purchase_date < ? GROUP BY i.category",
            (start, end),
        ).fetchall()
        return {r["c"]: round(float(r["t"]), 2) for r in rows}


def category_by_month(months_back: int = 3) -> list[dict]:
    today = date.today()
    first = today.replace(day=1)
    for _ in range(months_back - 1):
        first = (first - timedelta(days=1)).replace(day=1)
    me = me_id()
    with _connect() as con:
        rows = con.execute(
            f"SELECT substr(r.purchase_date,1,7) AS month, i.category AS category, "
            f"COALESCE(SUM({_my_amount('i', me)}),0) AS total "
            "FROM items i JOIN receipts r ON r.id=i.receipt_id "
            "WHERE r.purchase_date >= ? GROUP BY month, category ORDER BY month",
            (first.isoformat(),),
        ).fetchall()
        return [dict(r) for r in rows]


def month_items(month: str | None = None) -> list[dict]:
    """Rows for CSV export: date, store, item, category, line_total,
    my_share, paid_by — for the given 'YYYY-MM' month (default current)."""
    today = date.today()
    if month:
        y, m = int(month[:4]), int(month[5:7])
    else:
        y, m = today.year, today.month
    start = date(y, m, 1).isoformat()
    end = (date(y, m, 1) + timedelta(days=32)).replace(day=1).isoformat()
    me = me_id()
    with _connect() as con:
        rows = con.execute(
            f"SELECT r.purchase_date AS date, r.store AS store, "
            f"i.name AS item, i.category AS category, i.line_total AS line_total, "
            f"({_my_amount('i', me)}) AS my_share, "
            f"p.name AS paid_by "
            "FROM items i "
            "JOIN receipts r ON r.id=i.receipt_id "
            "JOIN people p ON p.id=r.paid_by "
            "WHERE r.purchase_date >= ? AND r.purchase_date < ? "
            "ORDER BY r.purchase_date, i.id",
            (start, end),
        ).fetchall()
        return [{k: round(float(r[k]), 2) if k in ("line_total", "my_share") else r[k]
                 for k in ("date", "store", "item", "category", "line_total", "my_share", "paid_by")}
                for r in rows]


# --- Balances (who owes whom, relative to you) ------------------------------
def balances() -> list[dict]:
    """Net balance per friend. Positive => they owe you; negative => you owe them."""
    me = me_id()
    net: dict[int, float] = {}
    with _connect() as con:
        items = con.execute(
            "SELECT i.id AS iid, i.line_total AS lt, r.paid_by AS payer "
            "FROM items i JOIN receipts r ON r.id=i.receipt_id"
        ).fetchall()
        shares = con.execute("SELECT item_id, person_id, weight FROM item_shares").fetchall()
    by_item: dict[int, dict[int, float]] = {}
    for s in shares:
        by_item.setdefault(s["item_id"], {})[s["person_id"]] = s["weight"]
    for it in items:
        sh = by_item.get(it["iid"], {me: 1})
        tot = sum(sh.values()) or 1
        payer = it["payer"]
        for pid, w in sh.items():
            amount = it["lt"] * w / tot
            if payer == me and pid != me:
                net[pid] = net.get(pid, 0) + amount        # they owe you
            elif payer != me and pid == me:
                net[payer] = net.get(payer, 0) - amount     # you owe the payer
    out = []
    for pid, amount in net.items():
        if abs(amount) >= 0.01:
            out.append({"person_id": pid, "name": person_name(pid), "net": round(amount, 2)})
    return sorted(out, key=lambda x: -x["net"])


# --- History / calendar -----------------------------------------------------
def months_with_data() -> list[str]:
    with _connect() as con:
        rows = con.execute(
            "SELECT DISTINCT substr(purchase_date,1,7) AS m FROM receipts ORDER BY m DESC"
        ).fetchall()
        return [r["m"] for r in rows]


def daily_my_totals(year: int, month: int) -> dict[int, float]:
    """Day-of-month -> your spend, for the calendar heatmap."""
    me = me_id()
    start = date(year, month, 1).isoformat()
    end = (date(year, month, 1) + timedelta(days=32)).replace(day=1).isoformat()
    with _connect() as con:
        rows = con.execute(
            f"SELECT r.purchase_date AS d, COALESCE(SUM({_my_amount('i', me)}),0) AS t "
            "FROM items i JOIN receipts r ON r.id=i.receipt_id "
            "WHERE r.purchase_date >= ? AND r.purchase_date < ? GROUP BY r.purchase_date",
            (start, end),
        ).fetchall()
        return {int(r["d"][8:10]): round(float(r["t"]), 2) for r in rows}


def days_with_spend(month: str) -> list[str]:
    with _connect() as con:
        rows = con.execute(
            "SELECT DISTINCT purchase_date FROM receipts WHERE substr(purchase_date,1,7)=? "
            "ORDER BY purchase_date", (month,),
        ).fetchall()
        return [r["purchase_date"] for r in rows]


def day_detail(day: str) -> list[dict]:
    """Receipts (with items, your share, and who shared each item) for one day."""
    me = me_id()
    with _connect() as con:
        receipts = con.execute(
            "SELECT id, store, total, currency, paid_by FROM receipts "
            "WHERE purchase_date=? ORDER BY id", (day,),
        ).fetchall()
        out = []
        for r in receipts:
            items = con.execute(
                f"SELECT i.id, i.name, i.category, i.line_total, ({_my_amount('i', me)}) AS mine "
                "FROM items i WHERE i.receipt_id=? ORDER BY i.id", (r["id"],),
            ).fetchall()
            detail_items = []
            for it in items:
                sharers = con.execute(
                    "SELECT p.name FROM item_shares s JOIN people p ON p.id=s.person_id "
                    "WHERE s.item_id=? AND s.weight>0 ORDER BY p.is_me DESC, p.name", (it["id"],),
                ).fetchall()
                detail_items.append({
                    "name": it["name"], "category": it["category"],
                    "line_total": float(it["line_total"]), "mine": round(float(it["mine"]), 2),
                    "sharers": [s["name"] for s in sharers],
                })
            out.append({
                "store": r["store"] or "Receipt", "total": float(r["total"]),
                "currency": r["currency"], "paid_by": person_name(r["paid_by"]),
                "my_total": round(sum(d["mine"] for d in detail_items), 2),
                "items": detail_items,
            })
        return out
