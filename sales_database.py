"""Lightweight SQLite storage for VOXY Business & Sales Mode.

Stores sales sessions, customer transactions, and line items in a normalized
local SQLite database. Existing records are always preserved across sessions.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


def _normalize_catalog_key(text: str) -> str:
    """Normalize Arabic/English product names for alias matching."""
    s = (text or "").strip().lower()
    # Normalize Arabic alef, taa marbuta, alef maksura
    s = re.sub(r"[أإآ]", "ا", s)
    s = s.replace("ة", "ه").replace("ى", "ي")
    # Remove tashkeel
    s = re.sub(r"[\u064b-\u065f\u0670]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


DEMO_CATALOG: List[Dict[str, Any]] = [
    # Vegetables (20)
    {"product_id": "PROD-001", "english_name": "Tomato", "arabic_name": "طماطم", "aliases": ["tomatoes", "قوطة", "قوطه", "طماطم بلدي"], "unit": "kg", "current_price": 20.0},
    {"product_id": "PROD-002", "english_name": "Potato", "arabic_name": "بطاطس", "aliases": ["potatoes"], "unit": "kg", "current_price": 15.0},
    {"product_id": "PROD-003", "english_name": "Onion", "arabic_name": "بصل", "aliases": ["onions"], "unit": "kg", "current_price": 12.0},
    {"product_id": "PROD-004", "english_name": "Cucumber", "arabic_name": "خيار", "aliases": ["cucumbers"], "unit": "kg", "current_price": 18.0},
    {"product_id": "PROD-005", "english_name": "Eggplant", "arabic_name": "باذنجان", "aliases": ["eggplants", "بتنجان", "بذنجان"], "unit": "kg", "current_price": 25.0},
    {"product_id": "PROD-006", "english_name": "Zucchini", "arabic_name": "كوسة", "aliases": ["courgette", "كوسه"], "unit": "kg", "current_price": 22.0},
    {"product_id": "PROD-007", "english_name": "Carrot", "arabic_name": "جزر", "aliases": ["carrots"], "unit": "kg", "current_price": 16.0},
    {"product_id": "PROD-008", "english_name": "Green Pepper", "arabic_name": "فلفل أخضر", "aliases": ["فلفل اخضر", "فلفل رومي", "pepper"], "unit": "kg", "current_price": 30.0},
    {"product_id": "PROD-009", "english_name": "Colored Pepper", "arabic_name": "فلفل ألوان", "aliases": ["فلفل الوان", "bell pepper"], "unit": "kg", "current_price": 65.0},
    {"product_id": "PROD-010", "english_name": "Lemon", "arabic_name": "ليمون", "aliases": ["lemons", "لمون"], "unit": "kg", "current_price": 35.0},
    {"product_id": "PROD-011", "english_name": "Garlic", "arabic_name": "ثوم", "aliases": ["توم"], "unit": "kg", "current_price": 80.0},
    {"product_id": "PROD-012", "english_name": "Lettuce", "arabic_name": "خس", "aliases": [], "unit": "piece", "current_price": 15.0},
    {"product_id": "PROD-013", "english_name": "Cabbage", "arabic_name": "كرنب", "aliases": ["ملفوف"], "unit": "piece", "current_price": 25.0},
    {"product_id": "PROD-014", "english_name": "Cauliflower", "arabic_name": "قرنبيط", "aliases": [], "unit": "piece", "current_price": 35.0},
    {"product_id": "PROD-015", "english_name": "Broccoli", "arabic_name": "بروكلي", "aliases": [], "unit": "kg", "current_price": 60.0},
    {"product_id": "PROD-016", "english_name": "Peas", "arabic_name": "بسلة", "aliases": ["بسله", "green peas"], "unit": "kg", "current_price": 35.0},
    {"product_id": "PROD-017", "english_name": "Green Beans", "arabic_name": "فاصوليا", "aliases": ["فاصوليا خضراء", "beans"], "unit": "kg", "current_price": 40.0},
    {"product_id": "PROD-018", "english_name": "Molokhia", "arabic_name": "ملوخية", "aliases": ["ملوخيه"], "unit": "kg", "current_price": 30.0},
    {"product_id": "PROD-019", "english_name": "Spinach", "arabic_name": "سبانخ", "aliases": [], "unit": "kg", "current_price": 25.0},
    {"product_id": "PROD-020", "english_name": "Okra", "arabic_name": "بامية", "aliases": ["باميه"], "unit": "kg", "current_price": 70.0},
    # Fruits (13)
    {"product_id": "PROD-021", "english_name": "Strawberry", "arabic_name": "فراولة", "aliases": ["strawberries", "فراوله"], "unit": "kg", "current_price": 80.0},
    {"product_id": "PROD-022", "english_name": "Banana", "arabic_name": "موز", "aliases": ["bananas"], "unit": "kg", "current_price": 40.0},
    {"product_id": "PROD-023", "english_name": "Apple", "arabic_name": "تفاح", "aliases": ["apples"], "unit": "kg", "current_price": 65.0},
    {"product_id": "PROD-024", "english_name": "Orange", "arabic_name": "برتقال", "aliases": ["oranges", "برتقان"], "unit": "kg", "current_price": 25.0},
    {"product_id": "PROD-025", "english_name": "Mandarin", "arabic_name": "يوسفي", "aliases": ["tangerine", "يوسفندي", "سفندي"], "unit": "kg", "current_price": 30.0},
    {"product_id": "PROD-026", "english_name": "Guava", "arabic_name": "جوافة", "aliases": ["جوافه"], "unit": "kg", "current_price": 35.0},
    {"product_id": "PROD-027", "english_name": "Mango", "arabic_name": "مانجو", "aliases": ["mangoes", "مانجا", "مانجه"], "unit": "kg", "current_price": 90.0},
    {"product_id": "PROD-028", "english_name": "Grapes", "arabic_name": "عنب", "aliases": ["grape"], "unit": "kg", "current_price": 75.0},
    {"product_id": "PROD-029", "english_name": "Watermelon", "arabic_name": "بطيخ", "aliases": [], "unit": "kg", "current_price": 20.0},
    {"product_id": "PROD-030", "english_name": "Melon", "arabic_name": "شمام", "aliases": ["cantaloupe", "كنتالوب"], "unit": "kg", "current_price": 35.0},
    {"product_id": "PROD-031", "english_name": "Pomegranate", "arabic_name": "رمان", "aliases": [], "unit": "kg", "current_price": 55.0},
    {"product_id": "PROD-032", "english_name": "Pear", "arabic_name": "كمثرى", "aliases": ["pears", "كمترى"], "unit": "kg", "current_price": 70.0},
    {"product_id": "PROD-033", "english_name": "Dates", "arabic_name": "بلح", "aliases": ["date", "تمر"], "unit": "kg", "current_price": 45.0},
    # Herbs (3)
    {"product_id": "PROD-034", "english_name": "Mint", "arabic_name": "نعناع", "aliases": [], "unit": "bundle", "current_price": 5.0},
    {"product_id": "PROD-035", "english_name": "Parsley", "arabic_name": "بقدونس", "aliases": [], "unit": "bundle", "current_price": 5.0},
    {"product_id": "PROD-036", "english_name": "Dill", "arabic_name": "شبت", "aliases": [], "unit": "bundle", "current_price": 5.0},
]


def default_db_path() -> Path:
    """Return the default SQLite database path inside ~/.local/share/voxy."""
    xdg_data = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg_data) if xdg_data else Path.home() / ".local" / "share"
    return base / "voxy" / "sales.db"


class SalesDatabase:
    """Normalized SQLite persistence for live sales sessions and transactions."""

    def __init__(self, db_path: Optional[str | Path] = None):
        self.db_path = Path(db_path) if db_path is not None else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sales_sessions (
                    session_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    status TEXT NOT NULL DEFAULT 'active'
                );

                CREATE TABLE IF NOT EXISTS sales_transactions (
                    transaction_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id INTEGER,
                    customer_name TEXT NOT NULL,
                    customer_number INTEGER,
                    transaction_date TEXT NOT NULL,
                    total_amount REAL NOT NULL DEFAULT 0.0,
                    currency TEXT NOT NULL DEFAULT 'EGP',
                    FOREIGN KEY (session_id) REFERENCES sales_sessions(session_id)
                );

                CREATE TABLE IF NOT EXISTS sales_items (
                    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    transaction_id INTEGER NOT NULL,
                    product_name TEXT NOT NULL,
                    quantity REAL NOT NULL,
                    unit TEXT NOT NULL DEFAULT 'unit',
                    unit_price REAL NOT NULL,
                    line_total REAL NOT NULL,
                    FOREIGN KEY (transaction_id) REFERENCES sales_transactions(transaction_id)
                        ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_tx_date
                    ON sales_transactions(transaction_date);
                CREATE INDEX IF NOT EXISTS idx_tx_session
                    ON sales_transactions(session_id);
                CREATE INDEX IF NOT EXISTS idx_items_tx
                    ON sales_items(transaction_id);

                CREATE TABLE IF NOT EXISTS product_catalog (
                    product_id TEXT PRIMARY KEY,
                    arabic_name TEXT NOT NULL,
                    english_name TEXT NOT NULL,
                    aliases TEXT NOT NULL DEFAULT '[]',
                    unit TEXT NOT NULL DEFAULT 'kg',
                    current_price REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    is_demo_price INTEGER NOT NULL DEFAULT 1
                );
                """
            )
            # Safe migrations for existing databases
            tx_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(sales_transactions)").fetchall()
            }
            if "customer_id" not in tx_cols:
                conn.execute("ALTER TABLE sales_transactions ADD COLUMN customer_id TEXT")

            item_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(sales_items)").fetchall()
            }
            if "product_id" not in item_cols:
                conn.execute("ALTER TABLE sales_items ADD COLUMN product_id TEXT")

        self.seed_demo_catalog()

    def seed_demo_catalog(self) -> int:
        """Populate product_catalog with demo items only if empty. Returns count."""
        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM product_catalog").fetchone()[0]
            if count > 0:
                return int(count)
            now = datetime.now().isoformat(timespec="seconds")
            conn.executemany(
                """
                INSERT INTO product_catalog (
                    product_id, arabic_name, english_name, aliases,
                    unit, current_price, created_at, updated_at, is_demo_price
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                [
                    (
                        item["product_id"],
                        item["arabic_name"],
                        item["english_name"],
                        json.dumps(item["aliases"], ensure_ascii=False),
                        item["unit"],
                        float(item["current_price"]),
                        now,
                        now,
                    )
                    for item in DEMO_CATALOG
                ],
            )
            return len(DEMO_CATALOG)

    def _row_to_product(self, row: sqlite3.Row) -> Dict[str, Any]:
        d = dict(row)
        try:
            d["aliases"] = json.loads(d.get("aliases") or "[]")
        except Exception:
            d["aliases"] = []
        d["is_demo_price"] = bool(d.get("is_demo_price", 0))
        return d

    def list_products(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM product_catalog ORDER BY product_id"
            ).fetchall()
            return [self._row_to_product(r) for r in rows]

    def lookup_product(self, query: str) -> Optional[Dict[str, Any]]:
        """Find a product by Arabic name, English name, or alias."""
        key = _normalize_catalog_key(query)
        if not key:
            return None
        for prod in self.list_products():
            candidates = [prod["arabic_name"], prod["english_name"], *prod.get("aliases", [])]
            for cand in candidates:
                if _normalize_catalog_key(cand) == key:
                    return prod
        return None

    def add_or_update_product(
        self,
        name: str,
        unit_price: float,
        unit: str = "kg",
        arabic_name: Optional[str] = None,
        english_name: Optional[str] = None,
        aliases: Optional[List[str]] = None,
        is_demo_price: bool = False,
    ) -> Dict[str, Any]:
        """Add a new product or update an existing product's price/unit."""
        existing = self.lookup_product(name)
        now = datetime.now().isoformat(timespec="seconds")
        if existing:
            with self._connect() as conn:
                conn.execute(
                    """
                    UPDATE product_catalog
                    SET current_price = ?, unit = ?, updated_at = ?, is_demo_price = ?
                    WHERE product_id = ?
                    """,
                    (
                        float(unit_price),
                        unit or existing["unit"],
                        now,
                        1 if is_demo_price else 0,
                        existing["product_id"],
                    ),
                )
            return self.lookup_product(existing["english_name"]) or existing

        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM product_catalog").fetchone()[0]
            prod_id = f"PROD-{count + 1:03d}"
            # Ensure uniqueness if custom IDs exist
            while conn.execute(
                "SELECT 1 FROM product_catalog WHERE product_id = ?", (prod_id,)
            ).fetchone():
                count += 1
                prod_id = f"PROD-{count + 1:03d}"

            ar_name = arabic_name or name
            en_name = english_name or name
            alias_list = list(aliases or [])
            conn.execute(
                """
                INSERT INTO product_catalog (
                    product_id, arabic_name, english_name, aliases,
                    unit, current_price, created_at, updated_at, is_demo_price
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    prod_id,
                    ar_name,
                    en_name,
                    json.dumps(alias_list, ensure_ascii=False),
                    unit or "unit",
                    float(unit_price),
                    now,
                    now,
                    1 if is_demo_price else 0,
                ),
            )
            row = conn.execute(
                "SELECT * FROM product_catalog WHERE product_id = ?", (prod_id,)
            ).fetchone()
            return self._row_to_product(row)

    def start_session(self, started_at: Optional[str] = None) -> int:
        ts = started_at or datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO sales_sessions (started_at, status) VALUES (?, 'active')",
                (ts,),
            )
            return int(cur.lastrowid)

    def end_session(self, session_id: int, ended_at: Optional[str] = None) -> None:
        ts = ended_at or datetime.now().isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                "UPDATE sales_sessions SET ended_at = ?, status = 'ended' WHERE session_id = ?",
                (ts, int(session_id)),
            )

    def get_session(self, session_id: int) -> Optional[Dict[str, Any]]:
        """Return session metadata for a given session_id."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sales_sessions WHERE session_id = ?",
                (int(session_id),),
            ).fetchone()
            return dict(row) if row else None

    def record_transaction(
        self,
        customer_name: str,
        items: List[Dict[str, Any]],
        session_id: Optional[int] = None,
        customer_number: Optional[int] = None,
        customer_id: Optional[str] = None,
        transaction_date: Optional[str] = None,
        currency: str = "EGP",
    ) -> Dict[str, Any]:
        """Save one customer purchase (1 transaction + >=1 items) atomically."""
        if not items:
            raise ValueError("Cannot record a transaction with no items.")

        tx_date = transaction_date or datetime.now().isoformat(timespec="seconds")
        prepared_items: List[Dict[str, Any]] = []
        total_amount = 0.0

        for raw in items:
            qty = float(raw["quantity"])
            unit_price = float(raw["unit_price"])
            if qty <= 0 or unit_price < 0:
                raise ValueError("Quantity must be positive and unit_price must be non-negative.")
            line_total = round(qty * unit_price, 2)
            total_amount = round(total_amount + line_total, 2)
            prepared_items.append(
                {
                    "product_id": raw.get("product_id"),
                    "product_name": str(raw["product_name"]).strip(),
                    "quantity": qty,
                    "unit": str(raw.get("unit") or "unit").strip(),
                    "unit_price": unit_price,
                    "line_total": line_total,
                }
            )

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            max_num = 0
            max_row = conn.execute(
                "SELECT MAX(customer_number) AS max_num FROM sales_transactions"
            ).fetchone()
            if max_row and max_row["max_num"] is not None:
                max_num = max(max_num, int(max_row["max_num"]))
            for cid_row in conn.execute(
                "SELECT customer_id FROM sales_transactions WHERE customer_id LIKE 'CUST-%'"
            ):
                cid = cid_row["customer_id"] or ""
                suffix = cid[5:]
                if suffix.isdigit():
                    max_num = max(max_num, int(suffix))

            next_num = max_num + 1
            cust_id = f"CUST-{next_num:04d}"
            clean_name = str(customer_name).strip()
            if clean_name in ("Customer", "العميل"):
                clean_name = f"{clean_name} {next_num}"

            cur = conn.execute(
                """
                INSERT INTO sales_transactions (
                    session_id, customer_id, customer_name, customer_number,
                    transaction_date, total_amount, currency
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    cust_id,
                    clean_name,
                    next_num,
                    tx_date,
                    total_amount,
                    currency,
                ),
            )
            tx_id = int(cur.lastrowid)

            conn.executemany(
                """
                INSERT INTO sales_items (
                    transaction_id, product_id, product_name, quantity, unit, unit_price, line_total
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        tx_id,
                        item.get("product_id"),
                        item["product_name"],
                        item["quantity"],
                        item["unit"],
                        item["unit_price"],
                        item["line_total"],
                    )
                    for item in prepared_items
                ],
            )

        return {
            "transaction_id": tx_id,
            "session_id": session_id,
            "customer_id": cust_id,
            "customer_name": clean_name,
            "customer_number": next_num,
            "transaction_date": tx_date,
            "total_amount": total_amount,
            "currency": currency,
            "items": prepared_items,
        }

    def get_transaction(self, transaction_id: int) -> Optional[Dict[str, Any]]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM sales_transactions WHERE transaction_id = ?",
                (int(transaction_id),),
            ).fetchone()
            if not row:
                return None
            items = conn.execute(
                "SELECT * FROM sales_items WHERE transaction_id = ? ORDER BY item_id",
                (int(transaction_id),),
            ).fetchall()
            tx = dict(row)
            tx["items"] = [dict(i) for i in items]
            return tx

    def get_transactions_for_date(
        self,
        target_date: Optional[str] = None,
        session_id: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Return transactions for a YYYY-MM-DD date (default today) and/or session_id."""
        day_prefix = target_date or date.today().isoformat()
        with self._connect() as conn:
            if session_id is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM sales_transactions
                    WHERE session_id = ?
                    ORDER BY transaction_id
                    """,
                    (int(session_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM sales_transactions
                    WHERE substr(transaction_date, 1, 10) = ?
                    ORDER BY transaction_id
                    """,
                    (day_prefix,),
                ).fetchall()

            results: List[Dict[str, Any]] = []
            for row in rows:
                tx = dict(row)
                items = conn.execute(
                    "SELECT * FROM sales_items WHERE transaction_id = ? ORDER BY item_id",
                    (tx["transaction_id"],),
                ).fetchall()
                tx["items"] = [dict(i) for i in items]
                results.append(tx)
            return results

    def get_transactions_for_session(self, session_id: int) -> List[Dict[str, Any]]:
        """Return all transactions for a specific session_id, with their items."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM sales_transactions
                WHERE session_id = ?
                ORDER BY transaction_id
                """,
                (session_id,),
            ).fetchall()
            results: List[Dict[str, Any]] = []
            for row in rows:
                tx = dict(row)
                items = conn.execute(
                    "SELECT * FROM sales_items WHERE transaction_id = ? ORDER BY item_id",
                    (tx["transaction_id"],),
                ).fetchall()
                tx["items"] = [dict(i) for i in items]
                results.append(tx)
            return results

    def get_all_transactions(self) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM sales_transactions ORDER BY transaction_id"
            ).fetchall()
            results: List[Dict[str, Any]] = []
            for row in rows:
                tx = dict(row)
                items = conn.execute(
                    "SELECT * FROM sales_items WHERE transaction_id = ? ORDER BY item_id",
                    (tx["transaction_id"],),
                ).fetchall()
                tx["items"] = [dict(i) for i in items]
                results.append(tx)
            return results

    def get_transactions_in_range(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Return completed transactions within [start_date, end_date] (YYYY-MM-DD inclusive)."""
        clauses = []
        params: List[Any] = []
        if start_date:
            clauses.append("substr(transaction_date, 1, 10) >= ?")
            params.append(start_date)
        if end_date:
            clauses.append("substr(transaction_date, 1, 10) <= ?")
            params.append(end_date)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            tx_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(sales_transactions)").fetchall()
            }
            if "status" in tx_cols:
                status_clause = "(status IS NULL OR LOWER(status) IN ('completed', 'complete', 'done', 'paid'))"
                where_sql = f"{where_sql} AND {status_clause}" if where_sql else f"WHERE {status_clause}"

            rows = conn.execute(
                f"SELECT * FROM sales_transactions {where_sql} ORDER BY transaction_date, transaction_id",
                tuple(params),
            ).fetchall()
            results: List[Dict[str, Any]] = []
            for row in rows:
                tx = dict(row)
                items = conn.execute(
                    "SELECT * FROM sales_items WHERE transaction_id = ? ORDER BY item_id",
                    (tx["transaction_id"],),
                ).fetchall()
                tx["items"] = [dict(i) for i in items]
                results.append(tx)
            return results

    def get_years_for_month(self, month: int) -> List[int]:
        """Return sorted distinct years that have transactions in the given month (1-12)."""
        month_str = f"{int(month):02d}"
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT substr(transaction_date, 1, 4) AS yr
                FROM sales_transactions
                WHERE substr(transaction_date, 6, 2) = ?
                ORDER BY yr
                """,
                (month_str,),
            ).fetchall()
            years: List[int] = []
            for r in rows:
                try:
                    years.append(int(r["yr"]))
                except (TypeError, ValueError):
                    continue
            return years

    def get_customers_summary(self) -> List[Dict[str, Any]]:
        """Return per-customer aggregated purchase summary."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    COALESCE(customer_id, '') AS customer_id,
                    MAX(customer_name) AS customer_name,
                    COUNT(*) AS total_transactions,
                    COALESCE(SUM(total_amount), 0.0) AS total_purchases,
                    MIN(transaction_date) AS first_purchase_date,
                    MAX(transaction_date) AS last_purchase_date
                FROM sales_transactions
                GROUP BY COALESCE(NULLIF(customer_id, ''), customer_name)
                ORDER BY MIN(transaction_id)
                """
            ).fetchall()
            return [dict(r) for r in rows]
