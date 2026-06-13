"""Tests for the splitting math in db.py — no UI, no real seed.db."""

import os
import tempfile
from datetime import date

os.environ["BONSAI_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "test.db")
os.environ["BONSAI_SEED_DB"] = "/nonexistent/seed.db"

import db

db.init_db()


def _fresh_db(tmp_path):
    """Give each test its own empty database."""
    import config
    config.DB_PATH = str(tmp_path / "test.db")
    import pathlib
    pathlib.Path(str(tmp_path / "test.db")).parent.mkdir(parents=True, exist_ok=True)
    db.init_db()


def _receipt_with_split(date_str="2026-06-01"):
    """Save a receipt with one item split 50/50 between You and a friend."""
    friend_id = db.add_person("Alice")
    me = db.me_id()
    items = [
        {
            "name": "Pizza",
            "qty": 1,
            "line_total": 20.0,
            "category": "groceries",
            "shares": {me: 1, friend_id: 1},
        }
    ]
    db.save_receipt(
        store="Test Shop",
        purchase_date=date_str,
        currency="EUR",
        total=20.0,
        items=items,
        paid_by=me,
    )
    return me, friend_id


def test_split_50_50(tmp_path):
    """An item split 50/50 → each owes half of line_total."""
    _fresh_db(tmp_path)
    me, friend_id = _receipt_with_split(date_str="2026-01-15")
    total = db.month_total(date(2026, 1, 1))
    assert abs(total - 10.0) < 0.01, f"Expected 10.0, got {total}"


def test_balances_friend_owes_me(tmp_path):
    """If You pay for an item only the friend consumes → friend owes you."""
    _fresh_db(tmp_path)
    me, friend_id = _receipt_with_split(date_str="2026-02-15")
    items2 = [
        {
            "name": "Salad",
            "qty": 1,
            "line_total": 30.0,
            "category": "healthy",
            "shares": {friend_id: 1},
        }
    ]
    db.save_receipt(
        store="Cafe",
        purchase_date="2026-02-16",
        currency="EUR",
        total=30.0,
        items=items2,
        paid_by=me,
    )
    bals = db.balances()
    alice = next(b for b in bals if b["name"] == "Alice")
    assert abs(alice["net"] - 40.0) < 0.01, f"Expected 40.0, got {alice['net']}"


def test_month_total_uses_my_share(tmp_path):
    """month_total() counts only my share, not the whole item total."""
    _fresh_db(tmp_path)
    me, friend_id = _receipt_with_split(date_str="2026-03-15")
    total = db.month_total(date(2026, 3, 1))
    assert abs(total - 10.0) < 0.01, f"Expected 10.0, got {total}"


def test_day_detail_mine_value(tmp_path):
    """day_detail() returns the correct per-item 'mine' value for a split item."""
    _fresh_db(tmp_path)
    me, friend_id = _receipt_with_split(date_str="2026-04-15")
    detail = db.day_detail("2026-04-15")
    assert len(detail) == 1, f"Expected 1 receipt, got {len(detail)}"
    receipt = detail[0]
    assert len(receipt["items"]) == 1, f"Expected 1 item, got {len(receipt['items'])}"
    item = receipt["items"][0]
    assert item["name"] == "Pizza"
    assert abs(item["mine"] - 10.0) < 0.01, f"Expected mine=10.0, got {item['mine']}"
