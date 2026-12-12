import hashlib
import math
import os
import re
import sqlite3
from decimal import Decimal
from datetime import datetime
from io import BytesIO
from pathlib import Path

import pandas as pd
from financial_decimal import decimal_value, product, cents, reciprocal

# SQLite's existing REAL schema remains a compatibility path, not exact storage.
# Binding decimal text avoids an additional application-side float conversion.
sqlite3.register_adapter(Decimal, str)

from utils import extract_beneficiary, infer_transaction_type, normalize_description, simplify_merchant


DATABASE_URL = os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or ""
USING_POSTGRES = bool(DATABASE_URL)
DEFAULT_SHARED_DIR = Path(os.getenv("ARETI_SHARED_FOLDER", r"C:\Users\Student\Dropbox\ARETI FILES ONE DRIVE"))
RENDER_DISK_DB_PATH = Path("/var/data/transactions.db")
DEFAULT_DB_PATH = (
    DEFAULT_SHARED_DIR / "transactions.db"
    if DEFAULT_SHARED_DIR.exists()
    else RENDER_DISK_DB_PATH
    if RENDER_DISK_DB_PATH.parent.exists()
    else Path(__file__).with_name("transactions.db")
)
DB_PATH = "PostgreSQL database" if USING_POSTGRES else os.getenv("ARETI_DB_PATH") or str(DEFAULT_DB_PATH)
_POSTGRES_POOL = None
DEFAULT_HIDDEN_TRANSACTION_IDS = "3421,3422,3423"
MAX_SAFE_FINANCIAL_AMOUNT = Decimal((2 ** 53) - 1) / 100


class ConcurrentTransactionEditError(RuntimeError):
    def __init__(self, transaction_id):
        super().__init__(
            f"Transaction ID {int(transaction_id)} changed in another tab or session. "
            "Reload the report and apply the edit again."
        )
        self.transaction_id = int(transaction_id)


def _hidden_transaction_ids():
    raw = os.getenv("HIDDEN_TRANSACTION_IDS", DEFAULT_HIDDEN_TRANSACTION_IDS).strip()
    if raw.casefold() in {"", "0", "false", "none"}:
        return []
    ids = []
    for token in re.split(r"[\s,;]+", raw):
        if token.strip().isdigit():
            ids.append(int(token.strip()))
    return sorted(set(ids))


def _hidden_filter_sql(column="id", prefix=" AND "):
    ids = _hidden_transaction_ids()
    if not ids:
        return "", []
    placeholders = ", ".join(["?"] * len(ids))
    return f"{prefix}{column} NOT IN ({placeholders})", ids


def _filter_hidden_transactions(df):
    ids = _hidden_transaction_ids()
    if not ids or df.empty or "id" not in df.columns:
        return df
    return df[~pd.to_numeric(df["id"], errors="coerce").isin(ids)].copy()


def _financially_active_sql(alias=""):
    prefix = f"{alias}." if alias else ""
    return f"""
        COALESCE({prefix}status, '') <> 'excluded'
        AND NOT (
            COALESCE(CAST({prefix}split_group_id AS TEXT), '') <> ''
            AND {prefix}split_parent_id IS NULL
            AND {prefix}split_allocation_index IS NULL
        )
    """


def filter_financially_active_transactions(df):
    if df is None or df.empty:
        return df
    active = df.copy()
    if "status" in active.columns:
        status_key = active["status"].fillna("").astype(str).str.strip().str.casefold()
    else:
        status_key = pd.Series("", index=active.index)
    if "split_group_id" in active.columns:
        split_group = active["split_group_id"].fillna("").astype(str).str.strip()
    else:
        split_group = pd.Series("", index=active.index)
    if "split_parent_id" in active.columns:
        split_parent = pd.to_numeric(active["split_parent_id"], errors="coerce")
    else:
        split_parent = pd.Series(pd.NA, index=active.index)
    if "split_allocation_index" in active.columns:
        split_allocation = pd.to_numeric(active["split_allocation_index"], errors="coerce")
    else:
        split_allocation = pd.Series(pd.NA, index=active.index)
    completed_split_parent = split_group.ne("") & split_parent.isna() & split_allocation.isna()
    return active[status_key.ne("excluded") & ~completed_split_parent].copy()


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _postgres_query(query):
    sql = query.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
    sql = sql.replace("INSERT OR IGNORE INTO", "INSERT INTO")

    if "INSERT OR REPLACE INTO rates" in query:
        sql = sql.replace("INSERT OR REPLACE INTO", "INSERT INTO")
        sql = sql.rstrip()
        sql += """
        ON CONFLICT(rate_month, rate_type) DO UPDATE SET
            rate_value = EXCLUDED.rate_value,
            created_at = EXCLUDED.created_at
        """
    elif "INSERT OR IGNORE INTO" in query:
        sql = sql.rstrip()
        sql += " ON CONFLICT DO NOTHING"

    return sql.replace("?", "%s")


class PostgresCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, query, params=None):
        from financial_writer_control import needs_guard, writer_guard
        if needs_guard(query):
            writer_guard(self._cursor)
        self._cursor.execute(_postgres_query(query), params)
        return self

    def executemany(self, query, params=None):
        from financial_writer_control import writer_guard
        writer_guard(self._cursor)
        self._cursor.executemany(_postgres_query(query), params or [])
        return self

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    @property
    def rowcount(self):
        return self._cursor.rowcount

    @property
    def description(self):
        return self._cursor.description

    def close(self):
        self._cursor.close()


class PostgresConnection:
    def __init__(self, connection, pool=None):
        self._connection = connection
        self._pool = pool
        self._closed = False

    def cursor(self):
        return PostgresCursor(self._connection.cursor())

    def commit(self):
        self._connection.commit()

    def rollback(self):
        self._connection.rollback()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._pool is not None:
            try:
                if not self._connection.closed:
                    self._connection.rollback()
                self._pool.putconn(self._connection, close=bool(self._connection.closed))
            except Exception:
                try:
                    self._pool.putconn(self._connection, close=True)
                except Exception:
                    try:
                        self._connection.close()
                    except Exception:
                        pass
            return
        self._connection.close()


def _reset_postgres_pool():
    global _POSTGRES_POOL
    if _POSTGRES_POOL is not None:
        try:
            _POSTGRES_POOL.closeall()
        except Exception:
            pass
    _POSTGRES_POOL = None


def _get_postgres_pool():
    global _POSTGRES_POOL
    if _POSTGRES_POOL is None:
        import psycopg2.pool

        pool_size = max(4, int(os.getenv("POSTGRES_POOL_SIZE", "12")))
        _POSTGRES_POOL = psycopg2.pool.SimpleConnectionPool(
            1,
            pool_size,
            DATABASE_URL,
            connect_timeout=10,
            sslmode=os.getenv("POSTGRES_SSLMODE", "require"),
        )
    return _POSTGRES_POOL


def get_connection():
    if USING_POSTGRES:
        pool = _get_postgres_pool()
        try:
            connection = pool.getconn()
        except Exception as exc:
            if "connection pool exhausted" not in str(exc).lower():
                raise
            _reset_postgres_pool()
            pool = _get_postgres_pool()
            connection = pool.getconn()
        if connection.closed:
            pool.putconn(connection, close=True)
            connection = pool.getconn()
        return PostgresConnection(connection, pool)
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(DB_PATH, check_same_thread=False)


def _table_columns(cur, table_name):
    if USING_POSTGRES:
        cur.execute("""
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = ?
        """, (table_name,))
        return {row[0] for row in cur.fetchall()}
    cur.execute(f"PRAGMA table_info({table_name})")
    return {row[1] for row in cur.fetchall()}


def _ensure_column(cur, table_name, column_name, definition):
    if column_name not in _table_columns(cur, table_name):
        cur.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}")


def init_db():
    conn = get_connection()
    if USING_POSTGRES:
        from financial_writer_control import read
        # A restarted read-only application must not attempt startup DDL while
        # an audited repair awaits verification. The durable fence is authoritative.
        if read(conn._connection)['state'] != 'NORMAL':
            conn.close()
            return
        conn.rollback()
    cur = conn.cursor()
    # Metadata is a snapshot of this initialisation only, never financial data.
    # Existing schemas need one metadata read per table rather than per column.
    column_sets = {}

    def ensure_column(table_name, column_name, definition):
        if table_name not in column_sets:
            column_sets[table_name] = _table_columns(cur, table_name)
        if column_name not in column_sets[table_name]:
            # Keep the existing authoritative missing-column check/DDL unchanged.
            _ensure_column(cur, table_name, column_name, definition)
            column_sets[table_name].add(column_name)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS category_list (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            category TEXT NOT NULL,
            subcategory TEXT DEFAULT '',
            report_group TEXT DEFAULT '',
            created_at TEXT,
            UNIQUE(category, subcategory)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS account_list (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_name TEXT NOT NULL,
            bank TEXT,
            account_number TEXT,
            currency TEXT,
            rate_type TEXT,
            created_at TEXT,
            UNIQUE(account_name, bank, account_number)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS rates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rate_month TEXT NOT NULL,
            rate_type TEXT NOT NULL,
            rate_value REAL NOT NULL,
            created_at TEXT,
            UNIQUE(rate_month, rate_type)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS statement_imports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            statement_hash TEXT UNIQUE NOT NULL,
            statement_name TEXT,
            imported_at TEXT,
            transaction_count INTEGER DEFAULT 0,
            duplicate_attempts INTEGER DEFAULT 0,
            last_duplicate_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS statement_balances (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            statement_hash TEXT UNIQUE NOT NULL,
            statement_name TEXT,
            account_name TEXT,
            bank TEXT,
            account_number TEXT,
            currency TEXT,
            period_start TEXT,
            period_end TEXT,
            opening_balance REAL,
            money_out REAL,
            money_in REAL,
            closing_balance REAL,
            source TEXT DEFAULT '',
            notes TEXT DEFAULT '',
            imported_at TEXT,
            updated_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS transaction_memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            original_description TEXT,
            normalized_description TEXT NOT NULL,
            beneficiary TEXT,
            transaction_type TEXT,
            category TEXT NOT NULL,
            subcategory TEXT DEFAULT '',
            first_seen TEXT,
            last_seen TEXT,
            times_seen INTEGER DEFAULT 1,
            UNIQUE(normalized_description, category, subcategory)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS classified_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            statement_hash TEXT,
            statement_name TEXT,
            row_hash TEXT,
            txn_date TEXT,
            original_description TEXT,
            normalized_description TEXT,
            amount REAL,
            currency TEXT,
            rate_type TEXT,
            fx_rate REAL,
            amount_usd REAL,
            account_name TEXT,
            bank TEXT,
            account_number TEXT,
            beneficiary TEXT,
            transaction_type TEXT,
            category TEXT,
            subcategory TEXT DEFAULT '',
            suggested_category TEXT,
            suggested_subcategory TEXT DEFAULT '',
            match_type TEXT,
            confidence REAL,
            reviewed INTEGER DEFAULT 0,
            status TEXT DEFAULT 'pending',
            dup_flag INTEGER DEFAULT 0,
            created_at TEXT,
            reviewed_at TEXT
        )
    """)

    for column_name, definition in {
        "duplicate_attempts": "INTEGER DEFAULT 0",
        "last_duplicate_at": "TEXT",
    }.items():
        ensure_column("statement_imports", column_name, definition)

    for column_name, definition in {
        "statement_hash": "TEXT",
        "statement_name": "TEXT",
        "row_hash": "TEXT",
        "currency": "TEXT",
        "rate_type": "TEXT",
        "fx_rate": "REAL",
        "amount_usd": "REAL",
        "account_name": "TEXT",
        "bank": "TEXT",
        "account_number": "TEXT",
        "subcategory": "TEXT DEFAULT ''",
        "suggested_category": "TEXT",
        "suggested_subcategory": "TEXT DEFAULT ''",
        "status": "TEXT DEFAULT 'pending'",
        "dup_flag": "INTEGER DEFAULT 0",
        "reviewed_at": "TEXT",
        "split_parent_id": "INTEGER",
        "split_group_id": "TEXT",
        "split_allocation_index": "INTEGER",
        "split_original_amount": "REAL",
    }.items():
        ensure_column("classified_transactions", column_name, definition)

    for column_name, definition in {
        "original_description": "TEXT",
        "subcategory": "TEXT DEFAULT ''",
    }.items():
        ensure_column("transaction_memory", column_name, definition)

    ensure_column("category_list", "report_group", "TEXT DEFAULT ''")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS report_delivery_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            report_month TEXT NOT NULL,
            delivery_type TEXT NOT NULL,
            recipient TEXT NOT NULL,
            status TEXT NOT NULL,
            sent_at TEXT NOT NULL,
            UNIQUE(report_month, delivery_type, recipient)
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS report_group_settings (
            report_group TEXT PRIMARY KEY,
            visible INTEGER DEFAULT 1,
            updated_at TEXT
        )
    """)
    ensure_column("report_group_settings", "third_link_visible", "INTEGER DEFAULT 0")
    ensure_column("report_group_settings", "ai_prompt", "TEXT DEFAULT ''")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS app_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT DEFAULT '',
            updated_at TEXT
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS transaction_change_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transaction_id INTEGER NOT NULL,
            field_name TEXT NOT NULL,
            old_value TEXT,
            new_value TEXT,
            source TEXT DEFAULT '',
            changed_at TEXT NOT NULL
        )
    """)

    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_classified_status
        ON classified_transactions(status, reviewed)
    """)
    # Read-path indexes only: these speed dashboard counts, Pending Review,
    # Database, import history, duplicate audit, and report setup joins without
    # changing any stored values or business rules.
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_classified_pending_sort
        ON classified_transactions(COALESCE(status, 'pending'), COALESCE(reviewed, 0), txn_date, id)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_classified_reviewed_sort
        ON classified_transactions(COALESCE(status, ''), COALESCE(reviewed, 0), txn_date, id)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_classified_report_drilldown
        ON classified_transactions(category, subcategory, txn_date)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_classified_account_date
        ON classified_transactions(account_name, bank, account_number, txn_date)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_classified_usd_backfill
        ON classified_transactions(amount_usd, amount, currency, rate_type, txn_date)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_classified_statement
        ON classified_transactions(statement_hash)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_classified_row_hash
        ON classified_transactions(row_hash)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_classified_split_parent
        ON classified_transactions(split_parent_id)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_classified_split_group
        ON classified_transactions(split_group_id)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_balances_account
        ON statement_balances(account_name, period_end)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_balances_statement
        ON statement_balances(statement_hash)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_imports_imported_at
        ON statement_imports(imported_at, id)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_category_report_group
        ON category_list(report_group, category, subcategory)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_rates_type_month
        ON rates(rate_type, rate_month)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_change_log_transaction
        ON transaction_change_log(transaction_id, id)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_memory_normalized
        ON transaction_memory(normalized_description, transaction_type)
    """)
    cur.execute("""
        CREATE INDEX IF NOT EXISTS idx_memory_category
        ON transaction_memory(category, subcategory)
    """)
    conn.commit()
    conn.close()


def _clean(value):
    if pd.isna(value):
        return ""
    return str(value).strip()


def _float_or_none(value):
    if value is None or pd.isna(value):
        return None
    text = str(value).strip()
    if not text:
        return None
    text = text.replace(",", "")
    try:
        return decimal_value(text)
    except ValueError:
        return None


def _optional_float_equal(left, right, tolerance=0.000001):
    left_value = _float_or_none(left)
    right_value = _float_or_none(right)
    if left_value is None or right_value is None:
        return left_value is None and right_value is None
    return left_value == right_value


def _split_amount_or_none(value):
    if value is None or pd.isna(value):
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _float_or_none(value)
    text = str(value).strip()
    if not text:
        return None
    text = re.sub(r"[\s$€£]", "", text)
    if text.startswith("-"):
        return None
    if "," in text and "." in text:
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif "," in text:
        parts = text.split(",")
        if len(parts) == 2 and 1 <= len(parts[1]) <= 2:
            text = f"{parts[0]}.{parts[1]}"
        else:
            text = "".join(parts)
    return _float_or_none(text)


def _canonical_date(value):
    parsed = pd.to_datetime(value, errors="coerce")
    if not pd.isna(parsed):
        return parsed.strftime("%Y-%m-%d")
    return _clean(value)


def _canonical_text(value):
    return re.sub(r"\s+", " ", _clean(value)).strip().upper()


def _canonical_account_number(value):
    text = _canonical_text(value)
    compact = re.sub(r"[^A-Z0-9]", "", text)
    return compact or text


_RATE_TYPE_TOKENS = [
    ("CHF", ("CHF",)),
    ("EUR", ("EUR", "EURO")),
    ("GBP", ("GBP", "POUND", "STERLING")),
    ("ILS", ("ILS", "SHEKEL", "SHEKELS")),
    ("KZT", ("KZT", "TENGE")),
    ("RUB", ("RUB", "RUBLE", "ROUBLE")),
    ("USD", ("USD", "DOLLAR")),
]


def _rate_type_for_currency(currency):
    currency = _clean(currency).upper()
    if not currency:
        return ""
    return "USD/USD" if currency == "USD" else f"{currency}/USD"


def _normalize_rate_type(rate_type, currency=""):
    text = _clean(rate_type).upper()
    if not text:
        return _rate_type_for_currency(currency)

    compact = re.sub(r"[^A-Z]", "", text)
    found = []
    for code, tokens in _RATE_TYPE_TOKENS:
        if any(token in compact for token in tokens):
            found.append(code)

    non_usd = [code for code in found if code != "USD"]
    if non_usd:
        return f"{non_usd[0]}/USD"
    if "USD" in found:
        return "USD/USD"

    return text.replace(" ", "")


def _transaction_line_key(row, include_account=True, amount_sign="signed"):
    date_value = _canonical_date(row.get("Date", row.get("txn_date", "")))
    amount = _float_or_none(row.get("Amount", row.get("amount", None)))
    normalized = _canonical_text(row.get("normalized_description", ""))
    if not normalized:
        normalized = _canonical_text(normalize_description(row.get("Description", row.get("original_description", ""))))
    if not date_value or amount is None or not normalized:
        return None
    if amount_sign == "absolute":
        amount = abs(amount)

    key = (
        date_value,
        f"{cents(amount):.2f}",
        normalized,
        _canonical_text(row.get("currency", "")),
        _canonical_text(row.get("bank", "")),
    )
    if include_account is True:
        account_number = _canonical_account_number(row.get("account_number", ""))
        account_identity = account_number or _canonical_text(row.get("account_name", ""))
        key += (account_identity,)
    elif include_account is False:
        account_name = _canonical_text(row.get("account_name", ""))
        if account_name:
            key += (account_name,)
    return key


def _transaction_account_match_scope(row):
    account_number = _canonical_account_number(row.get("account_number", ""))
    account_name = _canonical_text(row.get("account_name", ""))
    # If the selected/imported row has an account number, duplicate matching must
    # stay on that exact account. Relaxing to account-name or bank-level matching
    # can hide legitimate same-amount transactions from a different account.
    if account_number:
        return "exact_account"
    if account_name:
        return "account_name"
    return "bank_only"


def _existing_transaction_line_keys(cur, include_account=True):
    return set(_existing_transaction_line_lookup(cur, include_account=include_account))


def _existing_transaction_line_lookup(cur, include_account=True, amount_sign="signed"):
    cur.execute("""
        SELECT id, statement_name, txn_date, original_description, normalized_description,
               amount, currency, bank, account_number, account_name
        FROM classified_transactions
        WHERE amount IS NOT NULL
          AND (COALESCE(status, '') <> 'excluded' OR COALESCE(split_group_id, '') <> '')
    """)
    columns = [desc[0] for desc in cur.description]
    lookup = {}
    for values in cur.fetchall():
        row = dict(zip(columns, values))
        key = _transaction_line_key(row, include_account=include_account, amount_sign=amount_sign)
        if key and key not in lookup:
            lookup[key] = {
                "duplicate_source_id": row.get("id", ""),
                "duplicate_source_statement": row.get("statement_name", ""),
            }
    return lookup


def _is_revolut_transaction_row(row):
    return "REVOLUT" in _canonical_text(row.get("bank", ""))


def mark_duplicate_transactions(df):
    out = df.copy()
    if out.empty:
        out["dup_flag"] = False
        out["duplicate_reason"] = ""
        out["duplicate_source_statement"] = ""
        out["duplicate_source_id"] = ""
        return out

    # Construct only lookup variants that this preview can actually consult.
    # Every selected variant still reads the full protected historical row set;
    # matching keys, exclusion/SPLIT rules and commit-time checks are unchanged.
    scopes = {_transaction_account_match_scope(row) for _, row in out.iterrows()}
    revolut_scopes = {_transaction_account_match_scope(row) for _, row in out.iterrows()
                      if _is_revolut_transaction_row(row)}
    conn = get_connection()
    cur = conn.cursor()
    try:
        existing_lookup = _existing_transaction_line_lookup(cur)
        relaxed_lookup = _existing_transaction_line_lookup(cur, include_account=False) if scopes - {"exact_account"} else {}
        bank_level_lookup = _existing_transaction_line_lookup(cur, include_account=None) if "bank_only" in scopes else {}
        revolut_abs_lookup = _existing_transaction_line_lookup(cur, amount_sign="absolute") if revolut_scopes else {}
        revolut_relaxed_abs_lookup = _existing_transaction_line_lookup(cur, include_account=False, amount_sign="absolute") if revolut_scopes - {"exact_account"} else {}
        revolut_bank_abs_lookup = _existing_transaction_line_lookup(cur, include_account=None, amount_sign="absolute") if "bank_only" in revolut_scopes else {}
    finally:
        conn.close()

    flags = []
    reasons = []
    source_statements = []
    source_ids = []
    for _, row in out.iterrows():
        key = _transaction_line_key(row)
        if not key:
            flags.append(False)
            reasons.append("")
            source_statements.append("")
            source_ids.append("")
            continue
        match_scope = _transaction_account_match_scope(row)
        existing_match = existing_lookup.get(key)
        if not existing_match and match_scope != "exact_account":
            existing_match = relaxed_lookup.get(_transaction_line_key(row, include_account=False))
        if (
            not existing_match
            and match_scope == "bank_only"
            and _canonical_text(row.get("bank", ""))
        ):
            existing_match = bank_level_lookup.get(_transaction_line_key(row, include_account=None))
        duplicate_reason = "Already imported / overlapping statement"
        if not existing_match and _is_revolut_transaction_row(row):
            existing_match = revolut_abs_lookup.get(
                _transaction_line_key(row, amount_sign="absolute")
            )
            if not existing_match and match_scope != "exact_account":
                existing_match = revolut_relaxed_abs_lookup.get(
                    _transaction_line_key(row, include_account=False, amount_sign="absolute")
                )
            if (
                not existing_match
                and match_scope == "bank_only"
                and _canonical_text(row.get("bank", ""))
            ):
                existing_match = revolut_bank_abs_lookup.get(
                    _transaction_line_key(row, include_account=None, amount_sign="absolute")
                )
            if existing_match:
                duplicate_reason = "Already imported / overlapping Revolut statement (amount sign normalized)"
        if existing_match:
            flags.append(True)
            reasons.append(duplicate_reason)
            source_statements.append(existing_match.get("duplicate_source_statement", ""))
            source_ids.append(existing_match.get("duplicate_source_id", ""))
            continue
        flags.append(False)
        reasons.append("")
        source_statements.append("")
        source_ids.append("")

    out["dup_flag"] = flags
    out["duplicate_reason"] = reasons
    out["duplicate_source_statement"] = source_statements
    out["duplicate_source_id"] = source_ids
    return out


def _bool_from_value(value):
    if value is None or pd.isna(value):
        return False
    if isinstance(value, bool):
        return value
    text = str(value).strip().casefold()
    return text in {"1", "1.0", "true", "yes", "y", "reviewed", "checked"}


def _norm_col(name):
    return str(name).strip().lower().replace("_", " ")


def _read_excel(uploaded_file):
    uploaded_file.seek(0)
    return pd.read_excel(uploaded_file)


def replace_categories_from_excel(uploaded_file):
    df = _read_excel(uploaded_file)
    columns = {_norm_col(c): c for c in df.columns}
    category_col = columns.get("category") or df.columns[0]
    subcategory_col = columns.get("subcategory") or columns.get("sub category")
    report_group_col = (
        columns.get("categorisation for reporting")
        or columns.get("categorization for reporting")
        or columns.get("reporting category")
        or columns.get("report group")
    )

    rows = []
    for _, row in df.iterrows():
        category = _clean(row.get(category_col))
        if not category:
            continue
        subcategory = _clean(row.get(subcategory_col)) if subcategory_col else ""
        report_group = _clean(row.get(report_group_col)) if report_group_col else ""
        rows.append((category, subcategory, report_group, _now()))

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM category_list")
    cur.executemany(
        """
        INSERT OR IGNORE INTO category_list
        (category, subcategory, report_group, created_at)
        VALUES (?, ?, ?, ?)
        """,
        rows,
    )
    conn.commit()
    conn.close()
    return len(rows)


def replace_accounts_from_excel(uploaded_file):
    df = _read_excel(uploaded_file)
    columns = {_norm_col(c): c for c in df.columns}

    account_col = columns.get("account name") or columns.get("name")
    bank_col = columns.get("bank")
    number_col = columns.get("account number") or columns.get("iban")
    currency_col = columns.get("currency")
    rate_col = columns.get("rate type")

    if not account_col:
        raise ValueError("The accounts file must contain an 'Account Name' column.")

    rows = []
    for _, row in df.iterrows():
        account_name = _clean(row.get(account_col))
        if not account_name:
            continue
        currency = _clean(row.get(currency_col)).upper() if currency_col else ""
        rate_type = _normalize_rate_type(row.get(rate_col) if rate_col else "", currency)
        rows.append((
            account_name,
            _clean(row.get(bank_col)) if bank_col else "",
            _clean(row.get(number_col)) if number_col else "",
            currency,
            rate_type,
            _now(),
        ))

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM account_list")
    cur.executemany("""
        INSERT OR IGNORE INTO account_list
        (account_name, bank, account_number, currency, rate_type, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, rows)
    conn.commit()
    conn.close()
    return len(rows)


def _rate_type_from_label(label):
    return _normalize_rate_type(label)


def _rate_from_label_value(label, value):
    rate_type = _rate_type_from_label(label)
    rate_value = decimal_value(value)
    if not rate_type or rate_type == "USD/USD":
        return rate_type, rate_value

    source_currency = rate_type.split("/", 1)[0]
    text = _canonical_text(label)
    positions = {}
    for code, tokens in _RATE_TYPE_TOKENS:
        found = [text.find(token) for token in tokens if text.find(token) >= 0]
        if found:
            positions[code] = min(found)

    usd_pos = positions.get("USD")
    source_pos = positions.get(source_currency)
    if usd_pos is not None and source_pos is not None and usd_pos < source_pos and rate_value:
        rate_value = reciprocal(rate_value)
    return rate_type, rate_value


def _parse_rate_month_cell(value):
    if pd.isna(value):
        return pd.NaT
    if isinstance(value, datetime):
        return pd.to_datetime(value, errors="coerce")

    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        # Plain rate values such as 1.17 must not be interpreted as 1970 dates.
        number = float(value)
        if 20000 <= number <= 80000:
            return pd.to_datetime(number, unit="D", origin="1899-12-30", errors="coerce")
        return pd.NaT

    text = str(value).strip()
    if not text or re.fullmatch(r"[-+]?\d+(?:\.\d+)?", text):
        return pd.NaT
    return pd.to_datetime(text, errors="coerce")


def replace_rates_from_excel(uploaded_file):
    from financial_tabular import read_excel_exact
    raw = read_excel_exact(uploaded_file, header=None)
    rows = []

    for col in range(1, raw.shape[1]):
        month_value = None
        date_row = None
        for row in range(raw.shape[0]):
            candidate = _parse_rate_month_cell(raw.iat[row, col])
            if not pd.isna(candidate):
                month_value = raw.iat[row, col]
                date_row = row
                break
        month = _parse_rate_month_cell(month_value)
        if pd.isna(month):
            month_key = "1970-01-01"
            start_row = 0
        else:
            month_key = month.to_period("M").to_timestamp().strftime("%Y-%m-%d")
            start_row = (date_row or 0) + 1
        for row in range(start_row, raw.shape[0]):
            label = raw.iat[row, 0]
            value = _float_or_none(raw.iat[row, col])
            if pd.isna(label) or value is None or value == 0:
                continue
            rate_type, rate_value = _rate_from_label_value(label, value)
            if not rate_type:
                continue
            rows.append((month_key, rate_type, rate_value, _now()))

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM rates")
    cur.executemany("""
        INSERT OR REPLACE INTO rates (rate_month, rate_type, rate_value, created_at)
        VALUES (?, ?, ?, ?)
    """, rows)
    conn.commit()
    conn.close()
    return len(rows)


def get_categories(include_subcategories=False):
    conn = get_connection()
    try:
        if include_subcategories:
            return pd.read_sql_query("""
                SELECT category,
                       COALESCE(subcategory, '') AS subcategory,
                       COALESCE(report_group, '') AS report_group
                FROM category_list
                ORDER BY category, subcategory
            """, conn)
        df = pd.read_sql_query(
            "SELECT DISTINCT category FROM category_list ORDER BY category ASC",
            conn,
        )
    finally:
        conn.close()
    return df["category"].dropna().astype(str).tolist()


def get_subcategories(category=None):
    conn = get_connection()
    try:
        if category:
            df = pd.read_sql_query("""
                SELECT DISTINCT subcategory
                FROM category_list
                WHERE category = ? AND COALESCE(subcategory, '') <> ''
                ORDER BY subcategory
            """, conn, params=(category,))
        else:
            df = pd.read_sql_query("""
                SELECT DISTINCT subcategory
                FROM category_list
                WHERE COALESCE(subcategory, '') <> ''
                ORDER BY subcategory
            """, conn)
    finally:
        conn.close()
    return df["subcategory"].dropna().astype(str).tolist()


def _subcategory_parent_lookup(cur):
    cur.execute("""
        SELECT category, subcategory
        FROM category_list
        WHERE COALESCE(category, '') <> ''
          AND COALESCE(subcategory, '') <> ''
    """)
    parents = {}
    ambiguous = set()
    for category, subcategory in cur.fetchall():
        key = _clean(subcategory).casefold()
        if not key:
            continue
        category_value = _clean(category)
        existing = parents.get(key)
        if existing and existing != category_value:
            ambiguous.add(key)
            continue
        parents[key] = category_value
    for key in ambiguous:
        parents.pop(key, None)
    return parents


def get_report_group_settings():
    conn = get_connection()
    try:
        return pd.read_sql_query("""
            SELECT report_group, visible, third_link_visible, ai_prompt, updated_at
            FROM report_group_settings
            ORDER BY report_group
        """, conn)
    finally:
        conn.close()


def replace_report_group_settings(settings):
    conn = get_connection()
    cur = conn.cursor()
    now = _now()
    cur.execute("""
        SELECT report_group, visible, third_link_visible, ai_prompt
        FROM report_group_settings
    """)
    existing = {
        _clean(row[0]): {
            "visible": int(row[1] or 0),
            "third_link_visible": int(row[2] or 0),
            "ai_prompt": _clean(row[3]),
        }
        for row in cur.fetchall()
        if _clean(row[0])
    }
    cur.execute("DELETE FROM report_group_settings")
    rows = []
    for _, row in settings.iterrows():
        report_group = _clean(row.get("report_group"))
        if not report_group:
            continue
        previous = existing.get(report_group, {})
        visible = row.get("visible", previous.get("visible", 1))
        third_link_visible = row.get("third_link_visible", previous.get("third_link_visible", 0))
        ai_prompt = row.get("ai_prompt", previous.get("ai_prompt", ""))
        rows.append((
            report_group,
            int(bool(visible)),
            int(bool(third_link_visible)),
            _clean(ai_prompt),
            now,
        ))
    cur.executemany("""
        INSERT INTO report_group_settings
        (report_group, visible, third_link_visible, ai_prompt, updated_at)
        VALUES (?, ?, ?, ?, ?)
    """, rows)
    conn.commit()
    conn.close()
    return len(rows)


def get_app_settings():
    conn = get_connection()
    try:
        return pd.read_sql_query("""
            SELECT setting_key, setting_value, updated_at
            FROM app_settings
            ORDER BY setting_key
        """, conn)
    finally:
        conn.close()


def get_app_setting(setting_key, default=""):
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT setting_value
            FROM app_settings
            WHERE setting_key = ?
        """, (_clean(setting_key),))
        row = cur.fetchone()
        return row[0] if row else default
    finally:
        conn.close()


def set_app_setting(setting_key, setting_value):
    conn = get_connection()
    cur = conn.cursor()
    now = _now()
    cur.execute("""
        INSERT INTO app_settings (setting_key, setting_value, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(setting_key) DO UPDATE SET
            setting_value = excluded.setting_value,
            updated_at = excluded.updated_at
    """, (_clean(setting_key), _clean(setting_value), now))
    conn.commit()
    conn.close()
    return 1


def get_transaction_change_log(limit=300):
    conn = get_connection()
    try:
        return pd.read_sql_query("""
            SELECT l.id,
                   l.changed_at,
                   l.transaction_id,
                   t.txn_date,
                   t.account_name,
                   t.bank,
                   t.amount,
                   t.currency,
                   t.original_description,
                   l.field_name,
                   l.old_value,
                   l.new_value,
                   l.source
            FROM transaction_change_log l
            LEFT JOIN classified_transactions t ON t.id = l.transaction_id
            ORDER BY l.id DESC
            LIMIT ?
        """, conn, params=(int(limit),), coerce_float=False)
    finally:
        conn.close()


def _audit_transaction_change(cur, transaction_id, field_name, old_value, new_value, source):
    old_text = "" if old_value is None else str(old_value)
    new_text = "" if new_value is None else str(new_value)
    if old_text == new_text:
        return
    cur.execute("""
        INSERT INTO transaction_change_log
        (transaction_id, field_name, old_value, new_value, source, changed_at)
        VALUES (?, ?, ?, ?, ?, ?)
    """, (int(transaction_id), field_name, old_text, new_text, source, _now()))


def add_category(category, subcategory="", report_group=""):
    category = _clean(category)
    subcategory = _clean(subcategory)
    report_group = _clean(report_group)
    if not category:
        return
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        SELECT id, COALESCE(report_group, '')
        FROM category_list
        WHERE category = ? AND COALESCE(subcategory, '') = ?
        LIMIT 1
    """, (category, subcategory))
    existing = cur.fetchone()
    if existing:
        if report_group:
            cur.execute("""
                UPDATE category_list
                SET report_group = ?, created_at = ?
                WHERE id = ?
            """, (report_group, _now(), existing[0]))
    else:
        cur.execute("""
            INSERT INTO category_list (category, subcategory, report_group, created_at)
            VALUES (?, ?, ?, ?)
        """, (category, subcategory, report_group, _now()))
    conn.commit()
    conn.close()


def get_accounts():
    conn = get_connection()
    try:
        df = pd.read_sql_query("""
            SELECT id, account_name, bank, account_number, currency, rate_type
            FROM account_list
            ORDER BY account_name, bank, account_number
        """, conn)
    finally:
        conn.close()
    if not df.empty:
        df["rate_type"] = df.apply(
            lambda row: _normalize_rate_type(row.get("rate_type", ""), row.get("currency", "")),
            axis=1,
        )
    return df


def get_rates():
    conn = get_connection()
    try:
        df = pd.read_sql_query("""
            SELECT rate_month, rate_type, rate_value
            FROM rates
            ORDER BY rate_month DESC, rate_type
        """, conn, coerce_float=False)
    finally:
        conn.close()
    if not df.empty:
        df["rate_type"] = df["rate_type"].apply(_normalize_rate_type)
    return df


def get_latest_rate(rate_type, txn_date=None):
    rate_type = _normalize_rate_type(rate_type)
    if not rate_type:
        return None
    return _lookup_rate(_load_rate_lookup(), rate_type, txn_date)


def _remember_transaction_with_cursor(cur, original_description, normalized_description, beneficiary, transaction_type, category, subcategory=""):
    now = _now()
    cur.execute("""
        SELECT id, times_seen
        FROM transaction_memory
        WHERE normalized_description = ? AND category = ? AND COALESCE(subcategory, '') = ?
    """, (normalized_description, category, subcategory or ""))
    row = cur.fetchone()
    if row:
        memory_id, times_seen = row
        cur.execute("""
            UPDATE transaction_memory
            SET original_description = ?, beneficiary = ?, transaction_type = ?,
                last_seen = ?, times_seen = ?
            WHERE id = ?
        """, (original_description, beneficiary, transaction_type, now, times_seen + 1, memory_id))
    else:
        cur.execute("""
            INSERT INTO transaction_memory
            (original_description, normalized_description, beneficiary, transaction_type,
             category, subcategory, first_seen, last_seen, times_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
        """, (
            original_description,
            normalized_description,
            beneficiary,
            transaction_type,
            category,
            subcategory or "",
            now,
            now,
        ))


def remember_transaction(original_description, normalized_description, beneficiary, transaction_type, category, subcategory=""):
    conn = get_connection()
    cur = conn.cursor()
    _remember_transaction_with_cursor(
        cur,
        original_description,
        normalized_description,
        beneficiary,
        transaction_type,
        category,
        subcategory,
    )
    conn.commit()
    conn.close()


def get_memory():
    conn = get_connection()
    try:
        df = pd.read_sql_query("""
            SELECT id, original_description, normalized_description, beneficiary,
                   transaction_type, category, subcategory, first_seen, last_seen, times_seen
            FROM transaction_memory
            ORDER BY times_seen DESC, last_seen DESC
        """, conn)
        # Memory has no account columns. Recover context only from reviewed,
        # matching historical pairs, without backfilling or changing either table.
        contexts = pd.read_sql_query("""
            SELECT DISTINCT m.id, t.account_name, t.bank, t.account_number, t.currency,
                   CASE WHEN t.amount>0 THEN 1 WHEN t.amount<0 THEN -1 ELSE 0 END AS direction
            FROM transaction_memory m JOIN classified_transactions t
              ON t.normalized_description=m.normalized_description AND t.category=m.category
             AND COALESCE(t.subcategory,'')=COALESCE(m.subcategory,'')
            WHERE t.reviewed=1 AND t.split_parent_id IS NULL
        """, conn)
        df.attrs['approved_contexts'] = contexts.to_dict('records')
    finally:
        conn.close()
    return df


def import_memory_from_excel(uploaded_file):
    df = _read_excel(uploaded_file)
    columns = {_norm_col(c): c for c in df.columns}
    normalized_col = columns.get("normalized description") or columns.get("normalized_description")
    original_col = columns.get("original description") or columns.get("original_description")
    beneficiary_col = columns.get("beneficiary")
    transaction_type_col = columns.get("transaction type") or columns.get("transaction_type")
    category_col = columns.get("category")
    subcategory_col = columns.get("subcategory") or columns.get("sub category")
    first_seen_col = columns.get("first seen") or columns.get("first_seen")
    last_seen_col = columns.get("last seen") or columns.get("last_seen")
    times_seen_col = columns.get("times seen") or columns.get("times_seen")

    if not category_col:
        raise ValueError("The memory file must contain a category column.")
    if not normalized_col and not original_col:
        raise ValueError("The memory file must contain original_description or normalized_description.")

    conn = get_connection()
    cur = conn.cursor()
    imported = 0
    now = _now()

    for _, row in df.iterrows():
        original = _clean(row.get(original_col)) if original_col else ""
        normalized = _clean(row.get(normalized_col)) if normalized_col else ""
        if not normalized and original:
            normalized = simplify_merchant(normalize_description(original))
        category = _clean(row.get(category_col))
        if not normalized or not category:
            continue
        subcategory = _clean(row.get(subcategory_col)) if subcategory_col else ""
        beneficiary = _clean(row.get(beneficiary_col)) if beneficiary_col else extract_beneficiary(original)
        transaction_type = _clean(row.get(transaction_type_col)) if transaction_type_col else infer_transaction_type(original, 0)
        first_seen = _clean(row.get(first_seen_col)) if first_seen_col else now
        last_seen = _clean(row.get(last_seen_col)) if last_seen_col else now
        raw_times_seen = pd.to_numeric(row.get(times_seen_col), errors="coerce") if times_seen_col else None
        times_seen = int(raw_times_seen) if raw_times_seen is not None and not pd.isna(raw_times_seen) else 1

        cur.execute("""
            INSERT INTO transaction_memory
            (original_description, normalized_description, beneficiary, transaction_type,
             category, subcategory, first_seen, last_seen, times_seen)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(normalized_description, category, subcategory) DO UPDATE SET
                original_description = CASE
                    WHEN COALESCE(excluded.original_description, '') = ''
                    THEN transaction_memory.original_description
                    ELSE excluded.original_description
                END,
                beneficiary = CASE
                    WHEN COALESCE(excluded.beneficiary, '') = ''
                    THEN transaction_memory.beneficiary
                    ELSE excluded.beneficiary
                END,
                transaction_type = CASE
                    WHEN COALESCE(excluded.transaction_type, '') = ''
                    THEN transaction_memory.transaction_type
                    ELSE excluded.transaction_type
                END,
                first_seen = CASE
                    WHEN COALESCE(transaction_memory.first_seen, '') = ''
                    THEN excluded.first_seen
                    ELSE transaction_memory.first_seen
                END,
                last_seen = CASE
                    WHEN COALESCE(excluded.last_seen, '') = ''
                    THEN transaction_memory.last_seen
                    ELSE excluded.last_seen
                END,
                times_seen = CASE
                    WHEN COALESCE(transaction_memory.times_seen, 0) > COALESCE(excluded.times_seen, 0)
                    THEN transaction_memory.times_seen
                    ELSE excluded.times_seen
                END
        """, (
            original,
            normalized,
            beneficiary,
            transaction_type,
            category,
            subcategory,
            first_seen,
            last_seen,
            times_seen,
        ))
        imported += 1

    conn.commit()
    conn.close()
    return imported


def statement_already_imported(statement_hash):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM statement_imports WHERE statement_hash = ?", (statement_hash,))
    exists = cur.fetchone()[0] > 0
    if not exists:
        cur.execute("SELECT COUNT(*) FROM statement_balances WHERE source = ?", ("Safra document " + statement_hash,))
        exists = cur.fetchone()[0] > 0
    conn.close()
    return exists


def record_duplicate_statement_attempt(statement_hash):
    conn = get_connection()
    cur = conn.cursor()
    now = _now()
    cur.execute("""
        UPDATE statement_imports
        SET duplicate_attempts = COALESCE(duplicate_attempts, 0) + 1,
            last_duplicate_at = ?
        WHERE statement_hash = ?
    """, (now, statement_hash))
    conn.commit()
    changed = cur.rowcount
    conn.close()
    return changed


def statement_balance_exists(statement_hash):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM statement_balances WHERE statement_hash = ?", (statement_hash,))
    exists = cur.fetchone()[0] > 0
    if not exists:
        cur.execute("SELECT COUNT(*) FROM statement_balances WHERE source = ?", ("Safra document " + statement_hash,))
        exists = cur.fetchone()[0] > 0
    conn.close()
    return exists


def get_statement_account(statement_hash):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        SELECT account_name, bank, account_number, currency, rate_type
        FROM classified_transactions
        WHERE statement_hash = ?
        ORDER BY id
        LIMIT 1
    """, (statement_hash,))
    row = cur.fetchone()
    conn.close()
    if not row:
        return {}
    return {
        "account_name": row[0] or "",
        "bank": row[1] or "",
        "account_number": row[2] or "",
        "currency": row[3] or "",
        "rate_type": row[4] or "",
    }


def save_statement_balance(statement_hash, statement_name, balance, account=None, *, _connection=None):
    from datetime import timezone
    balance = balance or {}
    account = account or {}

    values = {
        "statement_hash": statement_hash,
        "statement_name": statement_name,
        "account_name": _clean(account.get("account_name", "")),
        "bank": _clean(account.get("bank", "") or balance.get("bank", "")),
        "account_number": _clean(account.get("account_number", "") or balance.get("account_number", "")),
        "currency": _clean(balance.get("currency") or account.get("currency", "")),
        "period_start": _clean(balance.get("period_start", "")),
        "period_end": _clean(balance.get("period_end", "")),
        "opening_balance": _float_or_none(balance.get("opening_balance")),
        "money_out": _float_or_none(balance.get("money_out")),
        "money_in": _float_or_none(balance.get("money_in")),
        "closing_balance": _float_or_none(balance.get("closing_balance")),
        "source": _clean(balance.get("source", "")),
        "notes": _clean(balance.get("notes", "")),
    }

    useful_values = [
        values["bank"],
        values["account_number"],
        values["period_start"],
        values["period_end"],
        values["opening_balance"],
        values["money_out"],
        values["money_in"],
        values["closing_balance"],
    ]
    if not any(value not in ("", None) for value in useful_values):
        return 0

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn = _connection if _connection is not None else get_connection()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO statement_balances
        (statement_hash, statement_name, account_name, bank, account_number, currency,
         period_start, period_end, opening_balance, money_out, money_in, closing_balance,
         source, notes, imported_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(statement_hash) DO UPDATE SET
            statement_name = excluded.statement_name,
            account_name = excluded.account_name,
            bank = excluded.bank,
            account_number = excluded.account_number,
            currency = excluded.currency,
            period_start = excluded.period_start,
            period_end = excluded.period_end,
            opening_balance = excluded.opening_balance,
            money_out = excluded.money_out,
            money_in = excluded.money_in,
            closing_balance = excluded.closing_balance,
            source = excluded.source,
            notes = CASE
                WHEN COALESCE(statement_balances.notes, '') = '' THEN excluded.notes
                ELSE statement_balances.notes
            END,
            updated_at = excluded.updated_at
    """, (
        values["statement_hash"],
        values["statement_name"],
        values["account_name"],
        values["bank"],
        values["account_number"],
        values["currency"],
        values["period_start"],
        values["period_end"],
        values["opening_balance"],
        values["money_out"],
        values["money_in"],
        values["closing_balance"],
        values["source"],
        values["notes"],
        now,
        now,
    ))
    if _connection is None:
        conn.commit()
    changed = cur.rowcount
    if _connection is None:
        conn.close()
    return changed


def _apply_balance_reconciliation(df):
    if df.empty:
        return df
    out = df.copy()

    def calculate(row):
        opening = _float_or_none(row.get("opening_balance"))
        money_in = _float_or_none(row.get("money_in"))
        money_out = _float_or_none(row.get("money_out"))
        closing = _float_or_none(row.get("closing_balance"))
        if any(value is None for value in [opening, money_in, money_out, closing]):
            return pd.Series({
                "calculated_closing": None,
                "reconciliation_difference": None,
                "reconciliation_status": "Missing data",
            })

        bank = _clean(row.get("bank", "")).lower()
        account_name = _clean(row.get("account_name", "")).lower()
        credit_style = any(token in f"{bank} {account_name}" for token in [
            "american express",
            "amex",
            "chase",
            "citi",
            "saphire",
            "sapphire",
            "card",
        ])
        if credit_style:
            calculated = opening + money_in + money_out
        else:
            calculated = opening + money_in + (money_out if money_out < 0 else -money_out)
        difference = round(closing - calculated, 2)
        status = "OK" if abs(difference) <= Decimal('0.05') else "Needs review"
        return pd.Series({
            "calculated_closing": round(calculated, 2),
            "reconciliation_difference": difference,
            "reconciliation_status": status,
        })

    reconciliation = out.apply(calculate, axis=1)
    for column in reconciliation.columns:
        out[column] = reconciliation[column]
    return out


def get_statement_balances():
    conn = get_connection()
    try:
        df = pd.read_sql_query("""
            SELECT id, statement_name, account_name, bank, account_number, currency,
                   period_start, period_end, opening_balance, money_out, money_in,
                   closing_balance, source, notes, imported_at, updated_at, statement_hash
            FROM statement_balances
            ORDER BY COALESCE(period_end, '') DESC, imported_at DESC, id DESC
        """, conn, coerce_float=False)
    finally:
        conn.close()
    return _apply_balance_reconciliation(df)


def get_import_history():
    conn = get_connection()
    try:
        df = pd.read_sql_query("""
            WITH first_tx AS (
                SELECT statement_hash,
                       MIN(account_name) AS account_name,
                       MIN(bank) AS bank,
                       MIN(account_number) AS account_number,
                       MIN(currency) AS currency
                FROM classified_transactions
                GROUP BY statement_hash
            )
            SELECT si.id,
                   si.statement_name,
                   si.imported_at,
                   si.transaction_count,
                   COALESCE(NULLIF(ft.account_name, ''), sb.account_name, '') AS account_name,
                   COALESCE(NULLIF(ft.bank, ''), sb.bank, '') AS bank,
                   CASE WHEN sb.source LIKE 'Safra document %'
                        THEN sb.account_number
                        ELSE COALESCE(NULLIF(ft.account_number, ''), sb.account_number, '')
                   END AS account_number,
                   COALESCE(NULLIF(ft.currency, ''), sb.currency, '') AS currency,
                   sb.period_start,
                   sb.period_end,
                   sb.opening_balance,
                   sb.money_in,
                   sb.money_out,
                   sb.closing_balance,
                   COALESCE(si.duplicate_attempts, 0) AS duplicate_attempts,
                   si.last_duplicate_at,
                   CASE
                       WHEN COALESCE(si.duplicate_attempts, 0) > 0
                           THEN 'Duplicate blocked (' || CAST(COALESCE(si.duplicate_attempts, 0) AS TEXT) || ')'
                       ELSE 'Imported'
                   END AS duplicate_status,
                   si.statement_hash
            FROM statement_imports si
            LEFT JOIN first_tx ft ON ft.statement_hash = si.statement_hash
            LEFT JOIN statement_balances sb ON sb.statement_hash = si.statement_hash
            ORDER BY si.imported_at DESC, si.id DESC
        """, conn, coerce_float=False)
    finally:
        conn.close()
    df = _apply_balance_reconciliation(df)
    if not df.empty:
        df["balance_status"] = df["reconciliation_status"].fillna("Missing data")
    from import_history import completed_history
    return completed_history(__import__(__name__), df)


def get_import_transaction_audit():
    conn = get_connection()
    try:
        df = pd.read_sql_query("""
            WITH tx AS (
                SELECT statement_hash,
                       COUNT(*) AS database_rows,
                       SUM(CASE
                           WHEN COALESCE(status, 'pending') = 'pending'
                                AND COALESCE(reviewed, 0) = 0
                           THEN 1 ELSE 0 END) AS pending_rows,
                       SUM(CASE
                           WHEN COALESCE(status, '') <> 'excluded'
                                AND (COALESCE(status, '') = 'reviewed'
                                     OR COALESCE(reviewed, 0) = 1)
                           THEN 1 ELSE 0 END) AS reviewed_rows,
                       SUM(CASE
                           WHEN COALESCE(status, '') = 'excluded'
                           THEN 1 ELSE 0 END) AS excluded_rows,
                       SUM(CASE WHEN COALESCE(dup_flag, 0) = 1 THEN 1 ELSE 0 END) AS duplicate_flagged_rows,
                       SUM(CASE
                           WHEN amount IS NOT NULL
                                AND ABS(COALESCE(amount, 0)) > 0.005
                                AND amount_usd IS NULL
                           THEN 1 ELSE 0 END) AS missing_usd_rows,
                       MIN(created_at) AS first_row_created_at,
                       MAX(created_at) AS last_row_created_at,
                       MIN(account_name) AS account_name,
                       MIN(bank) AS bank,
                       MIN(account_number) AS account_number,
                       MIN(currency) AS currency
                FROM classified_transactions
                GROUP BY statement_hash
            )
            SELECT si.id AS import_batch_id,
                   si.statement_name,
                   si.imported_at,
                   si.transaction_count AS imported_rows_recorded,
                   COALESCE(tx.database_rows, 0) AS database_rows,
                   COALESCE(tx.pending_rows, 0) AS pending_rows,
                   COALESCE(tx.reviewed_rows, 0) AS reviewed_rows,
                   COALESCE(tx.excluded_rows, 0) AS excluded_rows,
                   COALESCE(tx.duplicate_flagged_rows, 0) AS duplicate_flagged_rows,
                   COALESCE(tx.missing_usd_rows, 0) AS missing_usd_rows,
                   COALESCE(tx.account_name, '') AS account_name,
                   COALESCE(tx.bank, '') AS bank,
                   COALESCE(tx.account_number, '') AS account_number,
                   COALESCE(tx.currency, '') AS currency,
                   sb.period_start,
                   sb.period_end,
                   sb.opening_balance,
                   sb.money_in,
                   sb.money_out,
                   sb.closing_balance,
                   COALESCE(si.duplicate_attempts, 0) AS duplicate_attempts,
                   si.last_duplicate_at,
                   tx.first_row_created_at,
                   tx.last_row_created_at,
                   si.statement_hash
            FROM statement_imports si
            LEFT JOIN tx ON tx.statement_hash = si.statement_hash
            LEFT JOIN statement_balances sb ON sb.statement_hash = si.statement_hash
            ORDER BY si.imported_at DESC, si.id DESC
        """, conn, coerce_float=False)
    finally:
        conn.close()
    return df


def get_exact_duplicate_audit():
    conn = get_connection()
    try:
        if USING_POSTGRES:
            query = """
                WITH enriched AS (
                    SELECT t.*,
                           si.id AS import_batch_id,
                           si.imported_at,
                           sb.period_start,
                           sb.period_end
                    FROM classified_transactions t
                    LEFT JOIN statement_imports si ON si.statement_hash = t.statement_hash
                    LEFT JOIN statement_balances sb ON sb.statement_hash = t.statement_hash
                    WHERE COALESCE(t.status, '') <> 'excluded'
                )
                SELECT row_hash,
                       COUNT(*) AS duplicate_count,
                       COUNT(DISTINCT statement_hash) AS statement_files,
                       STRING_AGG(CAST(id AS TEXT), ', ' ORDER BY id) AS ids,
                       STRING_AGG(DISTINCT COALESCE(statement_name, ''), ' | ') AS statements,
                       STRING_AGG(DISTINCT CAST(import_batch_id AS TEXT), ', ') AS import_batch_ids,
                       STRING_AGG(DISTINCT COALESCE(imported_at, ''), ' | ') AS import_timestamps,
                       MIN(txn_date) AS txn_date,
                       MIN(currency) AS currency,
                       MIN(amount) AS amount,
                       MIN(account_name) AS account_name,
                       MIN(bank) AS bank,
                       MIN(account_number) AS account_number,
                       MIN(normalized_description) AS normalized_description,
                       STRING_AGG(DISTINCT COALESCE(category, '') || ' / ' || COALESCE(subcategory, ''), ' | ') AS category_subcategory_values,
                       CASE
                           WHEN COUNT(DISTINCT COALESCE(category, '') || ' / ' || COALESCE(subcategory, '')) > 1
                           THEN 'Conflict - stop and review'
                           ELSE 'No conflict detected'
                       END AS category_conflict,
                       SUM(CASE
                           WHEN COALESCE(status, 'pending') = 'pending' AND COALESCE(reviewed, 0) = 0
                           THEN 1 ELSE 0 END) AS pending_rows,
                       SUM(CASE
                           WHEN COALESCE(status, '') = 'reviewed' OR COALESCE(reviewed, 0) = 1
                           THEN 1 ELSE 0 END) AS reviewed_rows,
                       MIN(period_start) AS earliest_period_start,
                       MAX(period_end) AS latest_period_end,
                       'High' AS duplicate_confidence,
                       'Same generated row fingerprint/hash appears more than once.' AS audit_reason,
                       'Backup first; keep the row with the most complete data and manual corrections.' AS safe_cleanup_recommendation
                FROM enriched
                WHERE COALESCE(row_hash, '') <> ''
                GROUP BY row_hash
                HAVING COUNT(*) > 1
                ORDER BY duplicate_count DESC, txn_date DESC
            """
        else:
            query = """
                WITH enriched AS (
                    SELECT t.*,
                           si.id AS import_batch_id,
                           si.imported_at,
                           sb.period_start,
                           sb.period_end
                    FROM classified_transactions t
                    LEFT JOIN statement_imports si ON si.statement_hash = t.statement_hash
                    LEFT JOIN statement_balances sb ON sb.statement_hash = t.statement_hash
                    WHERE COALESCE(t.status, '') <> 'excluded'
                )
                SELECT row_hash,
                       COUNT(*) AS duplicate_count,
                       COUNT(DISTINCT statement_hash) AS statement_files,
                       GROUP_CONCAT(id) AS ids,
                       GROUP_CONCAT(DISTINCT COALESCE(statement_name, '')) AS statements,
                       GROUP_CONCAT(DISTINCT import_batch_id) AS import_batch_ids,
                       GROUP_CONCAT(DISTINCT COALESCE(imported_at, '')) AS import_timestamps,
                       MIN(txn_date) AS txn_date,
                       MIN(currency) AS currency,
                       MIN(amount) AS amount,
                       MIN(account_name) AS account_name,
                       MIN(bank) AS bank,
                       MIN(account_number) AS account_number,
                       MIN(normalized_description) AS normalized_description,
                       GROUP_CONCAT(DISTINCT COALESCE(category, '') || ' / ' || COALESCE(subcategory, '')) AS category_subcategory_values,
                       CASE
                           WHEN COUNT(DISTINCT COALESCE(category, '') || ' / ' || COALESCE(subcategory, '')) > 1
                           THEN 'Conflict - stop and review'
                           ELSE 'No conflict detected'
                       END AS category_conflict,
                       SUM(CASE
                           WHEN COALESCE(status, 'pending') = 'pending' AND COALESCE(reviewed, 0) = 0
                           THEN 1 ELSE 0 END) AS pending_rows,
                       SUM(CASE
                           WHEN COALESCE(status, '') = 'reviewed' OR COALESCE(reviewed, 0) = 1
                           THEN 1 ELSE 0 END) AS reviewed_rows,
                       MIN(period_start) AS earliest_period_start,
                       MAX(period_end) AS latest_period_end,
                       'High' AS duplicate_confidence,
                       'Same generated row fingerprint/hash appears more than once.' AS audit_reason,
                       'Backup first; keep the row with the most complete data and manual corrections.' AS safe_cleanup_recommendation
                FROM enriched
                WHERE COALESCE(row_hash, '') <> ''
                GROUP BY row_hash
                HAVING COUNT(*) > 1
                ORDER BY duplicate_count DESC, txn_date DESC
            """
        df = pd.read_sql_query(query, conn, coerce_float=False)
    finally:
        conn.close()
    return df


def get_cross_statement_duplicate_audit():
    conn = get_connection()
    try:
        if USING_POSTGRES:
            query = """
                WITH enriched AS (
                    SELECT t.*,
                           si.id AS import_batch_id,
                           si.imported_at,
                           sb.period_start,
                           sb.period_end
                    FROM classified_transactions t
                    LEFT JOIN statement_imports si ON si.statement_hash = t.statement_hash
                    LEFT JOIN statement_balances sb ON sb.statement_hash = t.statement_hash
                    WHERE COALESCE(t.status, '') <> 'excluded'
                )
                SELECT txn_date,
                       currency,
                       amount,
                       account_name,
                       bank,
                       account_number,
                       normalized_description,
                       COUNT(*) AS duplicate_count,
                       COUNT(DISTINCT statement_hash) AS statement_files,
                       STRING_AGG(CAST(id AS TEXT), ', ' ORDER BY id) AS ids,
                       STRING_AGG(DISTINCT COALESCE(statement_name, ''), ' | ') AS statements,
                       STRING_AGG(DISTINCT CAST(import_batch_id AS TEXT), ', ') AS import_batch_ids,
                       STRING_AGG(DISTINCT COALESCE(imported_at, ''), ' | ') AS import_timestamps,
                       STRING_AGG(DISTINCT COALESCE(period_start, '') || ' to ' || COALESCE(period_end, ''), ' | ') AS statement_ranges,
                       STRING_AGG(DISTINCT COALESCE(category, '') || ' / ' || COALESCE(subcategory, ''), ' | ') AS category_subcategory_values,
                       CASE
                           WHEN COUNT(DISTINCT COALESCE(category, '') || ' / ' || COALESCE(subcategory, '')) > 1
                           THEN 'Conflict - stop and review'
                           ELSE 'No conflict detected'
                       END AS category_conflict,
                       SUM(CASE
                           WHEN COALESCE(status, 'pending') = 'pending' AND COALESCE(reviewed, 0) = 0
                           THEN 1 ELSE 0 END) AS pending_rows,
                       SUM(CASE
                           WHEN COALESCE(status, '') = 'reviewed' OR COALESCE(reviewed, 0) = 1
                           THEN 1 ELSE 0 END) AS reviewed_rows,
                       MIN(created_at) AS first_seen,
                       MAX(created_at) AS last_seen,
                       'Possible - needs review' AS duplicate_confidence,
                       'Same date, amount, currency, normalized description, account and bank appear in more than one source statement. This can still be legitimate repeated spending.' AS audit_reason,
                       'Do not delete automatically. Review the source statements and preserve manual category/subcategory corrections.' AS safe_cleanup_recommendation
                FROM enriched
                WHERE amount IS NOT NULL
                  AND COALESCE(normalized_description, '') <> ''
                GROUP BY txn_date, currency, amount, account_name, bank, account_number, normalized_description
                HAVING COUNT(*) > 1 AND COUNT(DISTINCT statement_hash) > 1
                ORDER BY duplicate_count DESC, txn_date DESC
            """
        else:
            query = """
                WITH enriched AS (
                    SELECT t.*,
                           si.id AS import_batch_id,
                           si.imported_at,
                           sb.period_start,
                           sb.period_end
                    FROM classified_transactions t
                    LEFT JOIN statement_imports si ON si.statement_hash = t.statement_hash
                    LEFT JOIN statement_balances sb ON sb.statement_hash = t.statement_hash
                    WHERE COALESCE(t.status, '') <> 'excluded'
                )
                SELECT txn_date,
                       currency,
                       amount,
                       account_name,
                       bank,
                       account_number,
                       normalized_description,
                       COUNT(*) AS duplicate_count,
                       COUNT(DISTINCT statement_hash) AS statement_files,
                       GROUP_CONCAT(id) AS ids,
                       GROUP_CONCAT(DISTINCT COALESCE(statement_name, '')) AS statements,
                       GROUP_CONCAT(DISTINCT import_batch_id) AS import_batch_ids,
                       GROUP_CONCAT(DISTINCT COALESCE(imported_at, '')) AS import_timestamps,
                       GROUP_CONCAT(DISTINCT COALESCE(period_start, '') || ' to ' || COALESCE(period_end, '')) AS statement_ranges,
                       GROUP_CONCAT(DISTINCT COALESCE(category, '') || ' / ' || COALESCE(subcategory, '')) AS category_subcategory_values,
                       CASE
                           WHEN COUNT(DISTINCT COALESCE(category, '') || ' / ' || COALESCE(subcategory, '')) > 1
                           THEN 'Conflict - stop and review'
                           ELSE 'No conflict detected'
                       END AS category_conflict,
                       SUM(CASE
                           WHEN COALESCE(status, 'pending') = 'pending' AND COALESCE(reviewed, 0) = 0
                           THEN 1 ELSE 0 END) AS pending_rows,
                       SUM(CASE
                           WHEN COALESCE(status, '') = 'reviewed' OR COALESCE(reviewed, 0) = 1
                           THEN 1 ELSE 0 END) AS reviewed_rows,
                       MIN(created_at) AS first_seen,
                       MAX(created_at) AS last_seen,
                       'Possible - needs review' AS duplicate_confidence,
                       'Same date, amount, currency, normalized description, account and bank appear in more than one source statement. This can still be legitimate repeated spending.' AS audit_reason,
                       'Do not delete automatically. Review the source statements and preserve manual category/subcategory corrections.' AS safe_cleanup_recommendation
                FROM enriched
                WHERE amount IS NOT NULL
                  AND COALESCE(normalized_description, '') <> ''
                GROUP BY txn_date, currency, amount, account_name, bank, account_number, normalized_description
                HAVING COUNT(*) > 1 AND COUNT(DISTINCT statement_hash) > 1
                ORDER BY duplicate_count DESC, txn_date DESC
            """
        df = pd.read_sql_query(query, conn, coerce_float=False)
    finally:
        conn.close()
    return df


def update_statement_balance_rows(df):
    if df.empty:
        return 0
    conn = get_connection()
    cur = conn.cursor()
    now = _now()
    updated = 0
    for _, row in df.iterrows():
        if pd.isna(row.get("id")):
            continue
        cur.execute("""
            UPDATE statement_balances
            SET account_name = ?, bank = ?, account_number = ?, currency = ?,
                period_start = ?, period_end = ?, opening_balance = ?,
                money_out = ?, money_in = ?, closing_balance = ?, notes = ?,
                updated_at = ?
            WHERE id = ?
        """, (
            _clean(row.get("account_name", "")),
            _clean(row.get("bank", "")),
            _clean(row.get("account_number", "")),
            _clean(row.get("currency", "")),
            _clean(row.get("period_start", "")),
            _clean(row.get("period_end", "")),
            _float_or_none(row.get("opening_balance")),
            _float_or_none(row.get("money_out")),
            _float_or_none(row.get("money_in")),
            _float_or_none(row.get("closing_balance")),
            _clean(row.get("notes", "")),
            now,
            int(row["id"]),
        ))
        updated += cur.rowcount
    conn.commit()
    conn.close()
    return updated


def _digits(value):
    text = str(value or "").strip()
    if re.fullmatch(r"-?\d+\.0+", text):
        text = text.split(".", 1)[0]
    return re.sub(r"\D", "", text)


def _amex_member_label(value):
    return re.sub(r"\s+", " ", _clean(value)).strip()


def _dynamic_amex_account(row, default_account, accounts):
    card_member = _amex_member_label(row.get("card_member", ""))
    suffix_digits = _digits(row.get("source_account_number", ""))
    if not card_member and not suffix_digits:
        return _append_amex_card_member(default_account, "", remove_instruction=True)

    candidates = accounts.copy()
    if not candidates.empty and "bank" in candidates.columns:
        candidates = candidates[candidates["bank"].fillna("").astype(str).str.contains("AMEX", case=False, na=False)]

    if not candidates.empty and suffix_digits:
        for _, account_row in candidates.iterrows():
            account_digits = _digits(account_row.get("account_number", ""))
            if account_digits and account_digits.endswith(suffix_digits):
                return _append_amex_card_member(account_row.to_dict(), card_member)

    dynamic_rows = pd.DataFrame()
    if not candidates.empty:
        dynamic_rows = candidates[
            candidates["account_number"].fillna("").astype(str).str.contains("append", case=False, na=False)
        ]
    source_account = (
        dynamic_rows.iloc[0].to_dict()
        if not dynamic_rows.empty
        else default_account
    )
    if not card_member:
        return _append_amex_card_member(source_account, "", remove_instruction=True)

    return _append_amex_card_member(source_account, card_member, remove_instruction=True)


def _append_amex_card_member(account, card_member, remove_instruction=False):
    out = dict(account)
    account_number = _clean(out.get("account_number", ""))
    if remove_instruction:
        account_number = re.sub(r"\s*\[.*?\]\s*", "", account_number).strip()
    if not card_member:
        out["account_number"] = account_number
        return out
    if card_member.casefold() not in account_number.casefold():
        account_number = f"{account_number} {card_member}".strip()
    out["account_number"] = account_number
    return out


def _load_rate_lookup():
    conn = get_connection()
    try:
        rates = pd.read_sql_query("""
            SELECT rate_month, rate_type, rate_value
            FROM rates
            ORDER BY rate_type, rate_month DESC
        """, conn, coerce_float=False)
    finally:
        conn.close()
    if rates.empty:
        return {}
    rates["rate_type"] = rates["rate_type"].apply(_normalize_rate_type)
    rates["rate_month"] = pd.to_datetime(rates["rate_month"], errors="coerce")
    return {
        rate_type: frame.sort_values("rate_month", ascending=False).reset_index(drop=True)
        for rate_type, frame in rates.groupby("rate_type")
        if rate_type
    }


def _lookup_rate(rate_lookup, rate_type, txn_date=None):
    rate_type = _normalize_rate_type(rate_type)
    if not rate_type:
        return None
    if rate_type == "USD/USD":
        return Decimal(1)
    frame = rate_lookup.get(rate_type)
    if frame is None or frame.empty:
        return None
    month = pd.to_datetime(txn_date, errors="coerce")
    if pd.isna(month):
        return decimal_value(frame["rate_value"].iloc[0])
    month = month.to_period("M").to_timestamp()
    candidates = frame[frame["rate_month"] <= month]
    if candidates.empty:
        return decimal_value(frame["rate_value"].iloc[-1])
    return decimal_value(candidates["rate_value"].iloc[0])


def _resolve_rate_for_values(rate_lookup, rate_type="", currency="", txn_date=None):
    normalized_rate_type = _normalize_rate_type(rate_type, currency)
    currency_rate_type = _rate_type_for_currency(currency)
    candidates = []
    for candidate in [normalized_rate_type, currency_rate_type]:
        if candidate and candidate not in candidates:
            candidates.append(candidate)

    for candidate in candidates:
        rate = _lookup_rate(rate_lookup, candidate, txn_date)
        if rate is not None:
            return candidate, rate
    return normalized_rate_type or currency_rate_type, None


def _usd_from_amount(amount, rate):
    if rate is None or rate == 0:
        return None
    parsed_amount = _float_or_none(amount)
    parsed_rate = _float_or_none(rate)
    if parsed_amount is None or parsed_rate is None or parsed_rate == 0:
        return None
    return cents(product(parsed_amount, parsed_rate))


def _rate_type_from_account(account):
    rate_type = _normalize_rate_type(account.get("rate_type", ""), account.get("currency", ""))
    if rate_type:
        return rate_type
    return ""


def _safra_page_accounts(df, accounts):
    sections = df.attrs.get("safra_sections")
    if sections is None:
        if "statement_currency_source" in df and df.statement_currency_source.eq("Safra page header").any():
            raise ValueError("Safra page identity is missing; reprocess the statement.")
        return None
    def normalize(value, currency=""):
        compact = re.sub(r"\s", "", str(value)).upper()
        if "IBAN" in compact:
            match = re.fullmatch(r"CURRENTACCOUNT([A-Z]{3})/IBAN(CH\d{19})", compact)
            return match[2] if match and match[1] == currency else ""
        if compact.startswith("CH"):
            return compact if re.fullmatch(r"CH\d{19}", compact) else ""
        return compact.replace(".", "")
    resolved = {}
    for section in sections:
        candidates = accounts[
            accounts.bank.fillna("").str.contains("Safra", case=False, regex=False)
            & accounts.currency.fillna("").str.strip().str.upper().eq(section["statement_currency"])
            & accounts.account_number.map(lambda value: normalize(value, section["statement_currency"])).eq(
                normalize(section["source_iban"]))
        ]
        if len(candidates) != 1:
            raise ValueError("Safra page account must match exactly one existing Setup account.")
        page = section["source_page"]
        if page in resolved:
            raise ValueError("Duplicate Safra page identity.")
        resolved[page] = candidates.iloc[0].to_dict()
    for _, row in df.iterrows():
        matches = [section for section in sections if section["source_page"] == row.get("source_page")]
        if len(matches) != 1 or any(row.get(key) != value for key, value in matches[0].items()):
            raise ValueError("Safra transaction does not match its page header.")
    return resolved


def apply_account_and_rates(df, account):
    if df.attrs.get('revolut_sections'):
        from revolut_sections import apply_accounts
        import sys
        return apply_accounts(sys.modules[__name__], df)
    out = df.copy()
    account = account or {}

    rate_lookup = _load_rate_lookup()
    accounts = get_accounts()
    if df.attrs.get('sapphire_source'):
        from sapphire_balance_metadata import validate_preview
        validate_preview(df, df.attrs['statement_balance'], account, accounts)
    safra_accounts = _safra_page_accounts(df, accounts)
    cnb_selected = None
    if "statement_currency_source" in df and df.statement_currency_source.eq("CNB statement").any():
        from cnb_import import cnb_account
        cnb_selected = cnb_account(df, accounts)
    account_names = []
    banks = []
    account_numbers = []
    currencies = []
    currency_sources = []
    rate_types = []
    fx_rates = []
    usd_values = []

    for _, row in out.iterrows():
        row_account = (safra_accounts[row["source_page"]] if safra_accounts is not None
                       else _dynamic_amex_account(row, account, accounts))
        if cnb_selected is not None:
            row_account = cnb_selected
        statement_currency = _clean(row.get("statement_currency", "")).upper()
        existing_row_currency = _clean(row.get("currency", "")).upper()
        account_currency = _clean(row_account.get("currency", "")).upper()
        row_currency = statement_currency or existing_row_currency or account_currency
        if statement_currency:
            currency_source = _clean(row.get("statement_currency_source", "")) or "statement row"
        elif existing_row_currency:
            currency_source = "input currency column"
        elif account_currency:
            currency_source = "account setup fallback"
        else:
            currency_source = ""
        preferred_rate_type = _rate_type_for_currency(row_currency) if row_currency else _rate_type_from_account(row_account)
        rate_type, rate = _resolve_rate_for_values(rate_lookup, preferred_rate_type, row_currency, row.get("Date"))
        amount = decimal_value(row.get("Amount", 0) or 0)

        account_names.append(row_account.get("account_name", ""))
        banks.append(row_account.get("bank", ""))
        account_numbers.append(row_account.get("account_number", ""))
        currencies.append(row_currency)
        currency_sources.append(currency_source)
        rate_types.append(rate_type)

        if rate is None or rate == 0:
            fx_rates.append(None)
            usd_values.append(None)
        else:
            fx_rates.append(rate)
            usd_values.append(_usd_from_amount(amount, rate))

    out["account_name"] = account_names
    out["bank"] = banks
    out["account_number"] = account_numbers
    out["currency"] = currencies
    out["currency_source"] = currency_sources
    out["rate_type"] = rate_types
    out["fx_rate"] = fx_rates
    out["amount_usd"] = usd_values
    return out


def build_statement_hash(file_bytes):
    return hashlib.sha256(file_bytes).hexdigest()


def save_pending_transactions(df, statement_name, statement_hash, *, _connection=None, _batch=False):
    if df.attrs.get('revolut_sections'):
        if _connection is not None:
            raise ValueError('Revolut wallets require their own atomic document boundary.')
        from revolut_sections import save_sections
        import sys
        return save_sections(sys.modules[__name__], df, statement_name, statement_hash)
    from datetime import timezone
    from safra_duplicate_preview import is_existing_safra
    if is_existing_safra(statement_hash):
        return 0, True, 0
    if _connection is None and df.attrs.get("safra_sections"):
        from safra_history import save_sections
        return save_sections(__import__(__name__), df, statement_name, statement_hash)
    conn = _connection if _connection is not None else get_connection()
    cur = conn.cursor()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    cur.execute("""
        INSERT OR IGNORE INTO statement_imports
        (statement_hash, statement_name, imported_at, transaction_count)
        VALUES (?, ?, ?, 0)
    """, (statement_hash, statement_name, now))
    if cur.rowcount == 0:
        if _connection is None:
            conn.close()
        return 0, True, 0

    inserted = 0
    duplicate_lines = 0
    batch_rows = []
    if _batch:
        if _connection is None:
            raise ValueError('Batch persistence requires an owned atomic connection.')
        cur.execute('SELECT COUNT(*) FROM classified_transactions WHERE statement_hash=?', (statement_hash,))
        if cur.fetchone()[0]:
            raise ValueError('Batch source has orphaned transaction history.')
    existing_keys = _existing_transaction_line_keys(cur)
    relaxed_existing_keys = _existing_transaction_line_keys(cur, include_account=False)
    bank_level_existing_keys = _existing_transaction_line_keys(cur, include_account=None)
    revolut_abs_existing_keys = set(_existing_transaction_line_lookup(cur, amount_sign="absolute"))
    revolut_relaxed_abs_existing_keys = set(_existing_transaction_line_lookup(
        cur,
        include_account=False,
        amount_sign="absolute",
    ))
    revolut_bank_abs_existing_keys = set(_existing_transaction_line_lookup(
        cur,
        include_account=None,
        amount_sign="absolute",
    ))
    seen_row_hashes = set()

    for idx, row in df.reset_index(drop=True).iterrows():
        transaction_key = _transaction_line_key(row)
        match_scope = _transaction_account_match_scope(row)
        relaxed_key = (
            _transaction_line_key(row, include_account=False)
            if match_scope != "exact_account"
            else None
        )
        bank_level_key = (
            _transaction_line_key(row, include_account=None)
            if match_scope == "bank_only" and _canonical_text(row.get("bank", ""))
            else None
        )
        is_revolut = _is_revolut_transaction_row(row)
        revolut_abs_key = _transaction_line_key(row, amount_sign="absolute") if is_revolut else None
        revolut_relaxed_abs_key = (
            _transaction_line_key(row, include_account=False, amount_sign="absolute")
            if is_revolut and match_scope != "exact_account" else None
        )
        revolut_bank_abs_key = (
            _transaction_line_key(row, include_account=None, amount_sign="absolute")
            if is_revolut and match_scope == "bank_only" and _canonical_text(row.get("bank", "")) else None
        )
        row_hash_src = "|".join([
            statement_hash,
            str(idx),
            str(row.get("Date", "")),
            str(row.get("Amount", "")),
            str(row.get("Description", "")),
        ])
        row_hash = hashlib.sha256(row_hash_src.encode("utf-8")).hexdigest()
        if (
            bool(row.get("dup_flag", False))
            or (transaction_key and transaction_key in existing_keys)
            or (relaxed_key and relaxed_key in relaxed_existing_keys)
            or (bank_level_key and bank_level_key in bank_level_existing_keys)
            or (revolut_abs_key and revolut_abs_key in revolut_abs_existing_keys)
            or (revolut_relaxed_abs_key and revolut_relaxed_abs_key in revolut_relaxed_abs_existing_keys)
            or (revolut_bank_abs_key and revolut_bank_abs_key in revolut_bank_abs_existing_keys)
            or row_hash in seen_row_hashes
        ):
            duplicate_lines += 1
            continue

        if not _batch:
            cur.execute("SELECT COUNT(*) FROM classified_transactions WHERE row_hash = ?", (row_hash,))
            if cur.fetchone()[0] > 0:
                duplicate_lines += 1
                continue

        insert_query = """
            INSERT INTO classified_transactions
            (statement_hash, statement_name, row_hash, txn_date, original_description,
             normalized_description, amount, currency, rate_type, fx_rate, amount_usd,
             account_name, bank, account_number, beneficiary, transaction_type,
             category, subcategory, suggested_category, suggested_subcategory,
             match_type, confidence, reviewed, status, dup_flag, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 'pending', ?, ?)
        """
        insert_values = (
            statement_hash,
            statement_name,
            row_hash,
            str(row.get("Date", "")),
            str(row.get("Description", "")),
            str(row.get("normalized_description", "")),
            decimal_value(row.get("Amount", 0) or 0),
            str(row.get("currency", "")),
            str(row.get("rate_type", "")),
            None if pd.isna(row.get("fx_rate", None)) else row.get("fx_rate", None),
            None if pd.isna(row.get("amount_usd", None)) else row.get("amount_usd", None),
            str(row.get("account_name", "")),
            str(row.get("bank", "")),
            str(row.get("account_number", "")),
            str(row.get("beneficiary", "")),
            str(row.get("transaction_type", "")),
            str(row.get("suggested_category", "")),
            str(row.get("suggested_subcategory", "")),
            str(row.get("suggested_category", "")),
            str(row.get("suggested_subcategory", "")),
            str(row.get("match_type", "")),
            float(row.get("confidence", 0) or 0),
            int(bool(row.get("dup_flag", False))),
            now,
        )
        if _batch:
            batch_rows.append(insert_values)
        else:
            cur.execute(insert_query, insert_values)
        inserted += 1
        seen_row_hashes.add(row_hash)

    if batch_rows:
        # Same validated rows and duplicate keys; bounded multi-row INSERTs avoid
        # one network round trip per AMEX transaction. Other importers are unchanged.
        prefix = insert_query.split('VALUES', 1)[0] + 'VALUES '
        placeholders = insert_query.split('VALUES', 1)[1].strip()
        for start in range(0, len(batch_rows), 32):
            chunk = batch_rows[start:start+32]
            cur.execute(prefix + ','.join(placeholders for _ in chunk),
                        tuple(value for row in chunk for value in row))
    cur.execute("""
        UPDATE statement_imports
        SET transaction_count = ?
        WHERE statement_hash = ?
    """, (inserted, statement_hash))
    if _connection is None:
        conn.commit()
        conn.close()
    return inserted, False, duplicate_lines


def get_pending_transactions():
    from review_state import sql_predicates
    pending_sql, _ = sql_predicates()
    conn = get_connection()
    try:
        hidden_sql, hidden_params = _hidden_filter_sql()
        active_sql = _financially_active_sql()
        df = pd.read_sql_query(f"""
            SELECT *
            FROM classified_transactions
            WHERE {active_sql}
              AND {pending_sql}
            {hidden_sql}
            ORDER BY txn_date, id
        """, conn, params=hidden_params, coerce_float=False)
    finally:
        conn.close()
    return df


def get_saved_transactions():
    from review_state import sql_predicates
    _, reviewed_sql = sql_predicates()
    conn = get_connection()
    try:
        hidden_sql, hidden_params = _hidden_filter_sql()
        active_sql = _financially_active_sql()
        df = pd.read_sql_query(f"""
            SELECT *
            FROM classified_transactions
            WHERE {active_sql}
              AND {reviewed_sql}
              {hidden_sql}
            ORDER BY txn_date DESC, id DESC
        """, conn, params=hidden_params, coerce_float=False)
    finally:
        conn.close()
    return df


def get_all_transactions():
    conn = get_connection()
    try:
        hidden_sql, hidden_params = _hidden_filter_sql(prefix=" WHERE ")
        df = pd.read_sql_query(f"""
            SELECT *
            FROM classified_transactions
            {hidden_sql}
            ORDER BY id DESC
        """, conn, params=hidden_params, coerce_float=False)
    finally:
        conn.close()
    return df


def get_transaction_edit_states(transaction_ids):
    ids = sorted({int(value) for value in transaction_ids if pd.notna(value)})
    if not ids:
        return pd.DataFrame(columns=[
            "id", "category", "subcategory", "reviewed", "status", "amount", "amount_usd",
        ])
    placeholders = ", ".join(["?"] * len(ids))
    conn = get_connection()
    try:
        return pd.read_sql_query(
            f"""
            SELECT id, category, subcategory, reviewed, status, amount, amount_usd
            FROM classified_transactions
            WHERE id IN ({placeholders})
            ORDER BY id
            """,
            conn,
            params=ids,
            coerce_float=False,
        )
    finally:
        conn.close()


def _category_pair_exists(cur, category, subcategory):
    category = _clean(category)
    subcategory = _clean(subcategory)
    if not category:
        return False
    if subcategory:
        cur.execute("""
            SELECT COUNT(*)
            FROM category_list
            WHERE category = ? AND COALESCE(subcategory, '') = ?
        """, (category, subcategory))
        return int(cur.fetchone()[0] or 0) > 0
    cur.execute("""
        SELECT COUNT(*)
        FROM category_list
        WHERE category = ?
    """, (category,))
    return int(cur.fetchone()[0] or 0) > 0


def split_transaction(transaction_id, allocations):
    tx_id = int(transaction_id)
    cleaned_allocations = []
    seen_pairs = set()
    for index, allocation in enumerate(allocations, start=1):
        amount = _split_amount_or_none(allocation.get("amount"))
        category = _clean(allocation.get("category"))
        subcategory = _clean(allocation.get("subcategory"))
        if amount is None or amount <= 0:
            raise ValueError("Every split amount must be a positive number.")
        if not category:
            raise ValueError("Every split row must have a category.")
        pair_key = (category.casefold(), subcategory.casefold())
        if pair_key in seen_pairs:
            raise ValueError("Duplicate category/subcategory allocations are not allowed in one split.")
        seen_pairs.add(pair_key)
        cleaned_allocations.append({
            "amount": amount,
            "category": category,
            "subcategory": subcategory,
            "index": index,
        })

    if len(cleaned_allocations) < 2:
        raise ValueError("A split must contain at least two allocation rows.")

    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute("SELECT * FROM classified_transactions WHERE id = ?", (tx_id,))
        row = cur.fetchone()
        if not row:
            raise ValueError(f"Transaction ID {tx_id} was not found.")
        columns = [desc[0] for desc in cur.description]
        parent = dict(zip(columns, row))

        if parent.get("split_parent_id"):
            raise ValueError("This row is already a split allocation and cannot be split again.")
        cur.execute("SELECT COUNT(*) FROM classified_transactions WHERE split_parent_id = ?", (tx_id,))
        if int(cur.fetchone()[0] or 0) > 0:
            raise ValueError("This transaction has already been split.")
        if _clean(parent.get("status")).casefold() == "excluded":
            raise ValueError("Excluded transactions cannot be split.")

        original_amount = _float_or_none(parent.get("amount")) or Decimal(0)
        if abs(original_amount) <= Decimal('0.005'):
            raise ValueError("Zero-amount transactions cannot be split.")
        target_cents = int(round(abs(original_amount) * 100))
        allocated_cents = [int(round(item["amount"] * 100)) for item in cleaned_allocations]
        total_cents = sum(allocated_cents)
        if total_cents != target_cents:
            difference = Decimal(target_cents - total_cents) / 100
            raise ValueError(
                "Split amounts must equal the original transaction amount. "
                f"Current difference: {difference:.2f}."
            )

        for item in cleaned_allocations:
            if not _category_pair_exists(cur, item["category"], item["subcategory"]):
                label = item["category"] if not item["subcategory"] else f"{item['category']} / {item['subcategory']}"
                raise ValueError(f"Invalid category/subcategory allocation: {label}.")

        now = _now()
        split_group_id = hashlib.sha256(f"{tx_id}|{now}|{target_cents}".encode("utf-8")).hexdigest()[:16]
        sign = -1 if original_amount < 0 else 1
        parent_amount_usd = _float_or_none(parent.get("amount_usd"))
        parent_fx_rate = _float_or_none(parent.get("fx_rate"))
        parent_reviewed = int(parent.get("reviewed") or 0)
        parent_status = _clean(parent.get("status")).casefold() or ("reviewed" if parent_reviewed else "pending")
        child_reviewed = 1 if parent_reviewed or parent_status == "reviewed" else 0
        child_status = "reviewed" if child_reviewed else "pending"
        reviewed_at = now if child_reviewed else None

        cur.execute("""
            UPDATE classified_transactions
            SET status = 'excluded',
                split_group_id = ?,
                split_original_amount = ?
            WHERE id = ?
        """, (split_group_id, original_amount, tx_id))
        _audit_transaction_change(cur, tx_id, "status", parent.get("status", ""), "excluded", "transaction_split")
        _audit_transaction_change(cur, tx_id, "split_group_id", parent.get("split_group_id", ""), split_group_id, "transaction_split")

        insert_columns = [
            "statement_hash",
            "statement_name",
            "row_hash",
            "txn_date",
            "original_description",
            "normalized_description",
            "amount",
            "currency",
            "rate_type",
            "fx_rate",
            "amount_usd",
            "account_name",
            "bank",
            "account_number",
            "beneficiary",
            "transaction_type",
            "category",
            "subcategory",
            "suggested_category",
            "suggested_subcategory",
            "match_type",
            "confidence",
            "reviewed",
            "status",
            "dup_flag",
            "created_at",
            "reviewed_at",
            "split_parent_id",
            "split_group_id",
            "split_allocation_index",
            "split_original_amount",
        ]
        placeholders = ", ".join(["?"] * len(insert_columns))
        inserted = 0
        for item, cents in zip(cleaned_allocations, allocated_cents):
            child_amount = Decimal(sign * cents) / Decimal(100)
            if parent_amount_usd is not None and abs(original_amount) > Decimal('0.005'):
                child_amount_usd = round(parent_amount_usd * (child_amount / original_amount), 2)
            else:
                child_amount_usd = _usd_from_amount(child_amount, parent_fx_rate)
            row_hash_src = "|".join([
                str(parent.get("row_hash", "")),
                split_group_id,
                str(item["index"]),
                item["category"],
                item["subcategory"],
                f"{child_amount:.2f}",
            ])
            child_row_hash = hashlib.sha256(row_hash_src.encode("utf-8")).hexdigest()
            description = _clean(parent.get("original_description"))
            split_description = (
                f"{description} | Split {item['index']}/{len(cleaned_allocations)} "
                f"from transaction {tx_id}"
            )
            values = {
                "statement_hash": parent.get("statement_hash"),
                "statement_name": parent.get("statement_name"),
                "row_hash": child_row_hash,
                "txn_date": parent.get("txn_date"),
                "original_description": split_description,
                "normalized_description": parent.get("normalized_description"),
                "amount": child_amount,
                "currency": parent.get("currency"),
                "rate_type": parent.get("rate_type"),
                "fx_rate": parent.get("fx_rate"),
                "amount_usd": child_amount_usd,
                "account_name": parent.get("account_name"),
                "bank": parent.get("bank"),
                "account_number": parent.get("account_number"),
                "beneficiary": parent.get("beneficiary"),
                "transaction_type": parent.get("transaction_type"),
                "category": item["category"],
                "subcategory": item["subcategory"],
                "suggested_category": item["category"],
                "suggested_subcategory": item["subcategory"],
                "match_type": "split",
                "confidence": 1.0,
                "reviewed": child_reviewed,
                "status": child_status,
                "dup_flag": 0,
                "created_at": now,
                "reviewed_at": reviewed_at,
                "split_parent_id": tx_id,
                "split_group_id": split_group_id,
                "split_allocation_index": item["index"],
                "split_original_amount": original_amount,
            }
            cur.execute(
                f"""
                INSERT INTO classified_transactions
                ({', '.join(insert_columns)})
                VALUES ({placeholders})
                """,
                [values[column] for column in insert_columns],
            )
            inserted += cur.rowcount
            if child_reviewed:
                _remember_transaction_with_cursor(
                    cur,
                    split_description,
                    parent.get("normalized_description") or "",
                    parent.get("beneficiary") or "",
                    parent.get("transaction_type") or "",
                    item["category"],
                    item["subcategory"],
                )

        conn.commit()
        return {
            "parent_id": tx_id,
            "split_group_id": split_group_id,
            "inserted": inserted,
            "original_amount": original_amount,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def exclude_transactions(transaction_ids, reason=""):
    ids = [int(tx_id) for tx_id in transaction_ids if str(tx_id).strip()]
    if not ids:
        return 0

    conn = get_connection()
    cur = conn.cursor()
    updated = 0
    reason_text = _clean(reason)
    source = "database_exclude"
    if reason_text:
        source = f"{source}: {reason_text[:80]}"

    try:
        for tx_id in ids:
            cur.execute("""
                SELECT status
                FROM classified_transactions
                WHERE id = ?
            """, (tx_id,))
            existing = cur.fetchone()
            if not existing:
                continue
            before_status = existing[0] or ""
            if before_status == "excluded":
                continue
            cur.execute("""
                UPDATE classified_transactions
                SET status = 'excluded'
                WHERE id = ?
            """, (tx_id,))
            updated += cur.rowcount
            _audit_transaction_change(cur, tx_id, "status", before_status, "excluded", source)
        conn.commit()
    finally:
        conn.close()
    return updated


def restore_transactions(transaction_ids):
    ids = [int(tx_id) for tx_id in transaction_ids if str(tx_id).strip()]
    if not ids:
        return 0

    conn = get_connection()
    cur = conn.cursor()
    updated = 0
    try:
        for tx_id in ids:
            cur.execute("""
                SELECT status, reviewed
                FROM classified_transactions
                WHERE id = ?
            """, (tx_id,))
            existing = cur.fetchone()
            if not existing:
                continue
            before_status = existing[0] or ""
            if before_status != "excluded":
                continue
            restored_status = "reviewed" if int(existing[1] or 0) else "pending"
            cur.execute("""
                UPDATE classified_transactions
                SET status = ?
                WHERE id = ?
            """, (restored_status, tx_id))
            updated += cur.rowcount
            _audit_transaction_change(cur, tx_id, "status", before_status, restored_status, "database_restore")
        conn.commit()
    finally:
        conn.close()
    return updated


def get_dashboard_counts():
    from review_state import sql_predicates
    pending_sql, reviewed_sql = sql_predicates()
    conn = get_connection()
    try:
        cur = conn.cursor()
        counts = {}
        hidden_sql, hidden_params = _hidden_filter_sql()
        active_sql = _financially_active_sql()
        queries = {
            "categories": ("SELECT COUNT(*) FROM category_list", []),
            "accounts": ("SELECT COUNT(*) FROM account_list", []),
            "rates": ("SELECT COUNT(*) FROM rates", []),
            "pending": (f"""
                SELECT COUNT(*)
                FROM classified_transactions
                WHERE {active_sql}
                  AND {pending_sql}
                  {hidden_sql}
            """, hidden_params),
            "reviewed": (f"""
                SELECT COUNT(*)
                FROM classified_transactions
                WHERE {active_sql}
                  AND {reviewed_sql}
                  {hidden_sql}
            """, hidden_params),
            "memory": ("SELECT COUNT(*) FROM transaction_memory", []),
            "statements": ("SELECT COUNT(*) FROM statement_imports", []),
        }
        # One read snapshot/round trip; predicates and each count stay identical.
        keys = list(queries)
        selections = [f"({query.strip()}) AS {key}" for key, (query, _) in queries.items()]
        parameters = [value for _, params in queries.values() for value in params]
        cur.execute("SELECT " + ", ".join(selections), parameters)
        counts = {key: int(value) for key, value in zip(keys, cur.fetchone())}
    finally:
        conn.close()
    return counts


def save_reviewed_rows(df, *, income_edit=False):
    if df.empty:
        return 0
    conn = get_connection()
    cur = conn.cursor()
    now = _now()
    saved = 0
    subcategory_parent_lookup = _subcategory_parent_lookup(cur)
    # Convert the snapshot to the actual column type, without a tolerance.
    numeric_snapshots = {
        field: (
            "(json_populate_record(NULL::classified_transactions, "
            f"json_build_object('{field}', CAST(? AS TEXT)))).{field}"
            if USING_POSTGRES else "?"
        ) for field in ("amount", "amount_usd", "fx_rate")
    }

    expected = {}
    try:
        if USING_POSTGRES:
            cur.execute("SET LOCAL extra_float_digits = 3")
        if income_edit:
            if "amount" in df.columns:
                raise ValueError("Income edits cannot change financial fields.")
            if USING_POSTGRES:
                # The connection is transactional. Restore precision automatically
                # on commit/rollback, before returning it to the pool.
                cur.execute("SET LOCAL extra_float_digits = 3")
        for _, row in df.iterrows():
            reviewed = _bool_from_value(row.get("reviewed", False))
            tx_id = int(row["id"])
            category = _clean(row.get("category"))
            subcategory = _clean(row.get("subcategory"))
            parent_category = subcategory_parent_lookup.get(subcategory.casefold()) if subcategory else None
            if parent_category:
                category = parent_category

            cur.execute("""
                SELECT category, subcategory, reviewed, status,
                       original_description, normalized_description, beneficiary, transaction_type,
                       amount, amount_usd, currency, fx_rate,
                       split_parent_id, split_group_id, split_allocation_index
                FROM classified_transactions
                WHERE id = ?
            """, (tx_id,))
            before = cur.fetchone()
            if not before:
                raise ValueError(f"Transaction {tx_id} no longer exists.")
            before_category = before[0] or ""
            before_subcategory = before[1] or ""
            before_reviewed = int(_bool_from_value(before[2]))
            before_status = before[3] or ""
            before_amount = _float_or_none(before[8])
            before_amount_usd = _float_or_none(before[9])
            currency = _clean(before[10]).upper()
            before_fx_rate = _float_or_none(before[11])
            classification_changed = (
                _clean(category) != _clean(before_category)
                or _clean(subcategory) != _clean(before_subcategory)
            )
            if (
                reviewed or classification_changed
            ) and (not category or not _category_pair_exists(cur, category, subcategory)):
                raise ValueError(f"Invalid Category / Subcategory for transaction {tx_id}.")

            expected_category = row.get("_expected_category")
            expected_subcategory = row.get("_expected_subcategory")
            expected_reviewed = row.get("_expected_reviewed")
            expected_status = row.get("_expected_status", row.get("status") if income_edit else None)
            amount_supplied = "amount" in row.index and _bool_from_value(row.get("_amount_changed", True))
            # Display precision is not a financial edit. The exact SQL guards
            # below still protect the freshly read financial values from races.
            expected_amount = _float_or_none(row.get("_expected_amount")) if amount_supplied else None
            stale = (
                expected_status is not None
                and _clean(expected_status) != _clean(before_status)
            ) or (
                expected_category is not None
                and _clean(expected_category) != _clean(before_category)
            ) or (
                expected_subcategory is not None
                and _clean(expected_subcategory) != _clean(before_subcategory)
            ) or (
                expected_reviewed is not None
                and int(_bool_from_value(expected_reviewed)) != before_reviewed
            ) or (
                expected_amount is not None
                and (
                    before_amount is None
                    or expected_amount != before_amount
                )
            )
            if stale:
                raise ConcurrentTransactionEditError(tx_id)

            amount = before_amount
            amount_usd = before_amount_usd
            amount_changed = False
            if amount_supplied:
                amount = _float_or_none(row.get("amount"))
                if (
                    amount is None
                    or not amount.is_finite()
                    or abs(amount) > MAX_SAFE_FINANCIAL_AMOUNT
                ):
                    raise ValueError(f"Transaction {tx_id} has an invalid Amount.")
                amount = round(amount, 2)
                amount_changed = (
                    before_amount is None
                    or amount != before_amount
                )
                if amount_changed:
                    if before[12] is not None or _clean(before[13]) or before[14] is not None:
                        raise ValueError(
                            f"Transaction {tx_id} is linked to a split. "
                            "Its amount cannot be changed in Pending Review."
                        )
                    expected_amount_usd = _float_or_none(row.get("_expected_amount_usd"))
                    expected_fx_rate = _float_or_none(row.get("_expected_fx_rate"))
                    if (
                        expected_amount_usd is not None
                        and (
                            before_amount_usd is None
                            or expected_amount_usd != before_amount_usd
                        )
                    ) or (
                        expected_fx_rate is not None
                        and (
                            before_fx_rate is None
                            or expected_fx_rate != before_fx_rate
                        )
                    ):
                        raise ConcurrentTransactionEditError(tx_id)
                    effective_rate = Decimal(1) if currency == "USD" else before_fx_rate
                    amount_usd = _usd_from_amount(amount, effective_rate)
                    if amount_usd is None or not amount_usd.is_finite():
                        raise ValueError(
                            f"Transaction {tx_id} has no valid stored FX rate. "
                            "Its Amount was not changed."
                        )

            next_status = "reviewed" if reviewed else before_status or "pending"
            if (not amount_changed and not classification_changed
                    and int(reviewed) == before_reviewed and next_status == before_status):
                if reviewed:
                    saved += 1
                continue
            reviewed_value = int(reviewed)

            financial_assignments = ", amount = ?, amount_usd = ?" if amount_changed else ""
            financial_parameters = () if not amount_changed else (
                before[8] if not amount_changed else amount,
                before[9] if not amount_changed else amount_usd,
            )
            cur.execute(f"""
                UPDATE classified_transactions
                SET category = ?, subcategory = ?, reviewed = ?, status = ?,
                    reviewed_at = CASE WHEN ? = 1 THEN ? ELSE reviewed_at END{financial_assignments}
                WHERE id = ?
                  AND category IS NOT DISTINCT FROM ?
                  AND subcategory IS NOT DISTINCT FROM ?
                  AND reviewed IS NOT DISTINCT FROM ?
                  AND status IS NOT DISTINCT FROM ?
                  AND amount IS NOT DISTINCT FROM {numeric_snapshots["amount"]}
                  AND amount_usd IS NOT DISTINCT FROM {numeric_snapshots["amount_usd"]}
                  AND currency IS NOT DISTINCT FROM ?
                  AND fx_rate IS NOT DISTINCT FROM {numeric_snapshots["fx_rate"]}
            """, (
                category,
                subcategory,
                reviewed_value,
                next_status,
                reviewed_value,
                now,
                *financial_parameters,
                tx_id,
                before[0], before[1], before[2], before[3],
                before[8], before[9], before[10], before[11],
            ))
            if cur.rowcount != 1:
                raise ConcurrentTransactionEditError(tx_id)
            saved += 1
            expected[tx_id] = (
                category,
                subcategory,
                reviewed_value,
                next_status,
                amount,
                amount_usd,
            )
            _audit_transaction_change(cur, tx_id, "category", before_category, category, "pending_review_save")
            _audit_transaction_change(cur, tx_id, "subcategory", before_subcategory, subcategory, "pending_review_save")
            _audit_transaction_change(
                cur, tx_id, "reviewed", before_reviewed, reviewed_value, "pending_review_save"
            )
            _audit_transaction_change(
                cur, tx_id, "status", before_status, next_status, "pending_review_save"
            )
            _audit_transaction_change(cur, tx_id, "amount", before_amount, amount, "pending_review_save")
            _audit_transaction_change(cur, tx_id, "amount_usd", before_amount_usd, amount_usd, "pending_review_save")
            if amount_supplied:
                df.loc[df["id"].astype(int) == tx_id, "_saved_amount_usd"] = amount_usd
            if reviewed:
                _remember_transaction_with_cursor(
                    cur,
                    before[4] or "",
                    before[5] or "",
                    before[6] or "",
                    before[7] or "",
                    category,
                    subcategory,
                )

        if expected:
            placeholders = ",".join("?" for _ in expected)
            cur.execute(f"""
                SELECT id, category, subcategory, reviewed, status, amount, amount_usd
                FROM classified_transactions
                WHERE id IN ({placeholders})
            """, list(expected))
            verified = {int(stored[0]): stored for stored in cur.fetchall()}
            for tx_id, (
                category,
                subcategory,
                reviewed_value,
                status,
                amount,
                amount_usd,
            ) in expected.items():
                actual = verified.get(tx_id)
                if (
                    actual is None
                    or _clean(actual[1]) != category
                    or _clean(actual[2]) != subcategory
                    or int(actual[3] or 0) != reviewed_value
                    or _clean(actual[4]).casefold() != _clean(status).casefold()
                    or not _optional_float_equal(actual[5], amount)
                    or not _optional_float_equal(actual[6], amount_usd)
                ):
                    raise RuntimeError(f"Transaction {tx_id} could not be verified after saving.")
        conn.commit()
        return saved
    except (ValueError, ConcurrentTransactionEditError):
        conn.rollback()
        raise
    except Exception:
        conn.rollback()
        raise RuntimeError("The transaction edits could not be saved safely. Nothing was saved.") from None
    finally:
        conn.close()


def update_database_rows(df):
    if df.empty:
        return 0
    conn = get_connection()
    cur = conn.cursor()
    updated = 0
    text_columns = [
        "txn_date",
        "original_description",
        "currency",
        "rate_type",
        "account_name",
        "bank",
        "account_number",
        "category",
        "subcategory",
        "status",
        "match_type",
    ]
    number_columns = ["amount", "fx_rate", "amount_usd", "confidence"]
    bool_columns = ["reviewed", "dup_flag"]
    account_update_columns = {"txn_date", "amount", "currency", "rate_type", "account_name", "bank", "account_number"}
    rate_lookup = (
        _load_rate_lookup()
        if any(column in df.columns for column in account_update_columns)
        else {}
    )
    subcategory_parent_lookup = _subcategory_parent_lookup(cur)
    affected_statement_hashes = set()

    for _, row in df.iterrows():
        if "id" not in row or pd.isna(row.get("id")):
            continue
        row_id = int(row["id"])
        cur.execute("""
            SELECT statement_hash, txn_date, amount, currency, rate_type,
                   account_name, bank, account_number, category, subcategory,
                   status, reviewed
            FROM classified_transactions
            WHERE id = ?
        """, (row_id,))
        existing = cur.fetchone()
        if not existing:
            continue
        existing_row = {
            "statement_hash": existing[0],
            "txn_date": existing[1],
            "amount": existing[2],
            "currency": existing[3],
            "rate_type": existing[4],
            "account_name": existing[5],
            "bank": existing[6],
            "account_number": existing[7],
            "category": existing[8],
            "subcategory": existing[9],
            "status": existing[10],
            "reviewed": int(_bool_from_value(existing[11])),
        }
        row_values = row.to_dict()
        from review_state import edit_values
        try:
            row_values = edit_values(row_values, existing_row)
        except ValueError:
            conn.rollback()
            conn.close()
            raise
        if "subcategory" in row_values:
            selected_category = _clean(row_values.get("category")) if "category" in row_values else ""
            selected_subcategory = _clean(row_values.get("subcategory"))
            parent_category = (
                subcategory_parent_lookup.get(selected_subcategory.casefold())
                if selected_subcategory
                else None
            )
            if parent_category:
                if selected_category and selected_category.casefold() != parent_category.casefold():
                    row_values["subcategory"] = ""
                else:
                    row_values["category"] = parent_category
        effective_text_columns = [column for column in text_columns if column in row_values]
        assignments = []
        params = []
        recalculate_fx = any(column in df.columns for column in account_update_columns)

        reviewed_value = None
        if "reviewed" in row_values:
            reviewed_value = int(_bool_from_value(row_values.get("reviewed")))

        for column in effective_text_columns:
            if column not in row_values:
                continue
            if recalculate_fx and column == "rate_type":
                continue
            value = _clean(row_values.get(column))
            if column in {"currency", "rate_type"}:
                value = value.upper()
            if column == "rate_type":
                value = _normalize_rate_type(value, row_values.get("currency", existing_row.get("currency", "")))
            if column == "status" and not value:
                value = "reviewed" if reviewed_value else "pending"
            elif column == "status" and value.casefold() in {"pending", "reviewed", "excluded"}:
                value = value.casefold()
            assignments.append(f"{column} = ?")
            params.append(value)

        for column in number_columns:
            if column not in df.columns:
                continue
            if recalculate_fx and column in {"fx_rate", "amount_usd"}:
                continue
            assignments.append(f"{column} = ?")
            params.append(_float_or_none(row_values.get(column)))

        for column in bool_columns:
            if column not in row_values:
                continue
            value = int(_bool_from_value(row_values.get(column)))
            assignments.append(f"{column} = ?")
            params.append(value)

        if "status" not in row_values and reviewed_value is not None:
            assignments.append("status = ?")
            params.append("reviewed" if reviewed_value else "pending")

        if recalculate_fx:
            merged_date = row_values.get("txn_date") if "txn_date" in df.columns else existing_row.get("txn_date")
            merged_amount = row_values.get("amount") if "amount" in df.columns else existing_row.get("amount")
            merged_currency = (
                _clean(row_values.get("currency")).upper()
                if "currency" in df.columns
                else _clean(existing_row.get("currency")).upper()
            )
            merged_rate_type = _normalize_rate_type(
                row_values.get("rate_type") if "rate_type" in df.columns else existing_row.get("rate_type"),
                merged_currency,
            )
            merged_rate_type, merged_fx_rate = _resolve_rate_for_values(
                rate_lookup,
                merged_rate_type,
                merged_currency,
                merged_date,
            )
            merged_amount_usd = _usd_from_amount(merged_amount, merged_fx_rate)
            assignments.extend(["rate_type = ?", "fx_rate = ?", "amount_usd = ?"])
            params.extend([merged_rate_type, merged_fx_rate, merged_amount_usd])

        category = _clean(row_values.get("category")) if "category" in row_values else ""
        subcategory = _clean(row_values.get("subcategory")) if "subcategory" in row_values else ""
        status = _clean(row_values.get("status")).casefold() if "status" in row_values else ""
        if reviewed_value or status == "reviewed":
            assignments.append("reviewed_at = ?")
            params.append(_now())

        if not assignments:
            continue

        expected_category = (
            _clean(row_values.get("_expected_category"))
            if "_expected_category" in row_values
            else None
        )
        expected_subcategory = (
            _clean(row_values.get("_expected_subcategory"))
            if "_expected_subcategory" in row_values
            else None
        )
        expected_reviewed = (
            int(_bool_from_value(row_values.get("_expected_reviewed")))
            if "_expected_reviewed" in row_values
            else None
        )
        params.append(row_id)
        where_parts = ["id = ?"]
        if expected_category is not None:
            where_parts.append("COALESCE(category, '') = ?")
            stored_category = existing_row.get("category") or ""
            params.append(
                stored_category
                if _clean(stored_category) == expected_category
                else expected_category
            )
        if expected_subcategory is not None:
            where_parts.append("COALESCE(subcategory, '') = ?")
            stored_subcategory = existing_row.get("subcategory") or ""
            params.append(
                stored_subcategory
                if _clean(stored_subcategory) == expected_subcategory
                else expected_subcategory
            )
        if expected_reviewed is not None:
            where_parts.append("COALESCE(reviewed, 0) = ?")
            params.append(
                (existing[11] if existing[11] is not None else 0)
                if int(_bool_from_value(existing[11])) == expected_reviewed
                else expected_reviewed
            )
        if "_expected_status" in row_values:
            where_parts.append("COALESCE(status, '') = ?")
            params.append("" if pd.isna(row_values["_expected_status"]) else row_values["_expected_status"])
        cur.execute(
            f"""
            UPDATE classified_transactions
            SET {', '.join(assignments)}
            WHERE {' AND '.join(where_parts)}
            """,
            params,
        )
        if (
            expected_category is not None
            or expected_subcategory is not None
            or expected_reviewed is not None
            or "_expected_status" in row_values
        ) and cur.rowcount == 0:
            conn.rollback()
            conn.close()
            raise ConcurrentTransactionEditError(row_id)
        updated += cur.rowcount
        for column in effective_text_columns:
            if column in row_values and column in existing_row:
                new_value = _clean(row_values.get(column))
                if column in {"currency", "rate_type"}:
                    new_value = new_value.upper()
                if column == "status" and not new_value:
                    new_value = "reviewed" if reviewed_value else "pending"
                elif column == "status" and new_value.casefold() in {"pending", "reviewed", "excluded"}:
                    new_value = new_value.casefold()
                _audit_transaction_change(
                    cur,
                    row_id,
                    column,
                    existing_row.get(column, ""),
                    new_value,
                    "database_edit",
                )
        for column in bool_columns:
            if column in row_values and column in existing_row:
                _audit_transaction_change(
                    cur,
                    row_id,
                    column,
                    existing_row.get(column, 0),
                    int(_bool_from_value(row_values.get(column))),
                    "database_edit",
                )
        if "status" not in row_values and reviewed_value is not None:
            _audit_transaction_change(
                cur,
                row_id,
                "status",
                existing_row.get("status", ""),
                "reviewed" if reviewed_value else "pending",
                "database_edit",
            )
        if recalculate_fx and existing_row.get("statement_hash"):
            affected_statement_hashes.add(existing_row["statement_hash"])
        if reviewed_value or status == "reviewed":
            cur.execute("""
                SELECT original_description, normalized_description, beneficiary, transaction_type
                FROM classified_transactions
                WHERE id = ?
            """, (row_id,))
            stored = cur.fetchone()
            if stored and category:
                _remember_transaction_with_cursor(
                    cur,
                    stored[0] or "",
                    stored[1] or "",
                    stored[2] or "",
                    stored[3] or "",
                    category,
                    subcategory,
                )
    for statement_hash in affected_statement_hashes:
        cur.execute("""
            SELECT account_name, bank, account_number, currency
            FROM classified_transactions
            WHERE statement_hash = ?
              AND COALESCE(account_name, '') <> ''
            GROUP BY account_name, bank, account_number, currency
            ORDER BY COUNT(*) DESC, MIN(id)
            LIMIT 1
        """, (statement_hash,))
        account_row = cur.fetchone()
        if account_row:
            cur.execute("""
                UPDATE statement_balances
                SET account_name = ?, bank = ?, account_number = ?, currency = ?, updated_at = ?
                WHERE statement_hash = ?
            """, (
                account_row[0] or "",
                account_row[1] or "",
                account_row[2] or "",
                account_row[3] or "",
                _now(),
                statement_hash,
            ))
    conn.commit()
    conn.close()
    return updated


def backfill_missing_usd_amounts():
    conn = get_connection()
    try:
        rate_lookup = _load_rate_lookup()
        tx = pd.read_sql_query("""
            SELECT id, txn_date, amount, currency, rate_type, fx_rate
            FROM classified_transactions
            WHERE amount IS NOT NULL
              AND (
                  amount_usd IS NULL
                  OR CAST(amount_usd AS TEXT) = ''
                  OR UPPER(TRIM(CAST(amount_usd AS TEXT))) IN ('NONE', 'NULL', 'NAN', 'N/A')
                  OR (ABS(COALESCE(amount_usd, 0)) <= 0.005 AND ABS(COALESCE(amount, 0)) > 0.005)
              )
        """, conn, coerce_float=False)
        if tx.empty:
            return 0

        cur = conn.cursor()
        updated = 0
        for _, row in tx.iterrows():
            currency = _clean(row.get("currency", "")).upper()
            rate_type, lookup_rate = _resolve_rate_for_values(
                rate_lookup,
                row.get("rate_type", ""),
                currency,
                row.get("txn_date"),
            )
            fx_rate = _float_or_none(row.get("fx_rate"))
            if fx_rate is None or fx_rate == 0:
                fx_rate = lookup_rate
            amount_usd = _usd_from_amount(row.get("amount"), fx_rate)
            if amount_usd is None:
                continue
            cur.execute("""
                UPDATE classified_transactions
                SET rate_type = ?, fx_rate = ?, amount_usd = ?
                WHERE id = ?
            """, (rate_type, fx_rate, amount_usd, int(row["id"])))
            updated += cur.rowcount
        conn.commit()
        return updated
    finally:
        conn.close()


def import_database_updates_from_excel(uploaded_file):
    from financial_tabular import read_excel_exact
    df = read_excel_exact(uploaded_file)
    if df.empty:
        return 0

    column_map = {}
    aliases = {
        "id": "id",
        "transaction id": "id",
        "txn id": "id",
        "date": "txn_date",
        "txn date": "txn_date",
        "transaction date": "txn_date",
        "status": "status",
        "reviewed": "reviewed",
        "reviewed box": "reviewed",
        "account": "account_name",
        "account name": "account_name",
        "company": "account_name",
        "entity": "account_name",
        "name": "account_name",
        "owner": "account_name",
        "who made the expense": "account_name",
        "bank": "bank",
        "bank name": "bank",
        "account number": "account_number",
        "iban": "account_number",
        "currency": "currency",
        "amount": "amount",
        "statement amount": "amount",
        "usd amount": "amount_usd",
        "amount usd": "amount_usd",
        "usd equivalent": "amount_usd",
        "fx rate": "fx_rate",
        "rate": "fx_rate",
        "rate type": "rate_type",
        "full statement description": "original_description",
        "statement description": "original_description",
        "original description": "original_description",
        "category": "category",
        "sub category": "subcategory",
        "subcategory": "subcategory",
        "match type": "match_type",
        "confidence": "confidence",
        "duplicate": "dup_flag",
        "dup flag": "dup_flag",
    }

    for column in df.columns:
        normalized = _norm_col(column)
        if normalized in aliases:
            column_map[column] = aliases[normalized]

    df = df.rename(columns=column_map)
    if "id" not in df.columns:
        raise ValueError("The uploaded Excel must include the ID column from the database export.")

    allowed = [
        "id",
        "txn_date",
        "status",
        "reviewed",
        "account_name",
        "bank",
        "account_number",
        "currency",
        "amount",
        "amount_usd",
        "fx_rate",
        "rate_type",
        "original_description",
        "category",
        "subcategory",
        "match_type",
        "confidence",
        "dup_flag",
    ]
    usable = [column for column in allowed if column in df.columns]
    return update_database_rows(df[usable].copy())


def insert_manual_transaction(txn_date, description, amount, category, subcategory, account):
    account = account or {}
    description = _clean(description)
    category = _clean(category)
    subcategory = _clean(subcategory)
    if not description:
        raise ValueError("Description is required.")
    if not category:
        raise ValueError("Category is required.")

    parsed_date = pd.to_datetime(txn_date, errors="coerce")
    date_text = parsed_date.strftime("%Y-%m-%d") if not pd.isna(parsed_date) else _clean(txn_date)
    amount = decimal_value(amount or 0)
    normalized = simplify_merchant(normalize_description(description))
    beneficiary = extract_beneficiary(description)
    transaction_type = infer_transaction_type(description, amount)
    rate_type = _normalize_rate_type(account.get("rate_type", ""), account.get("currency", ""))
    fx_rate = get_latest_rate(rate_type, date_text)
    amount_usd = _usd_from_amount(amount, fx_rate)
    now = _now()

    row_hash_src = "|".join([
        "manual",
        date_text,
        str(amount),
        description,
        _clean(account.get("account_name", "")),
    ])
    row_hash = hashlib.sha256(row_hash_src.encode("utf-8")).hexdigest()

    conn = get_connection()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) FROM classified_transactions WHERE row_hash = ?", (row_hash,))
    if cur.fetchone()[0] > 0:
        conn.close()
        return 0

    cur.execute("""
        INSERT OR IGNORE INTO classified_transactions
        (statement_hash, statement_name, row_hash, txn_date, original_description,
         normalized_description, amount, currency, rate_type, fx_rate, amount_usd,
         account_name, bank, account_number, beneficiary, transaction_type,
         category, subcategory, suggested_category, suggested_subcategory,
         match_type, confidence, reviewed, status, dup_flag, created_at, reviewed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'reviewed', 0, ?, ?)
    """, (
        "manual",
        "Manual entry",
        row_hash,
        date_text,
        description,
        normalized,
        amount,
        _clean(account.get("currency", "")),
        rate_type,
        fx_rate,
        amount_usd,
        _clean(account.get("account_name", "")),
        _clean(account.get("bank", "")),
        _clean(account.get("account_number", "")),
        beneficiary,
        transaction_type,
        category,
        subcategory,
        category,
        subcategory,
        "manual",
        1.0,
        now,
        now,
    ))
    inserted = cur.rowcount
    conn.commit()
    conn.close()
    if inserted:
        remember_transaction(description, normalized, beneficiary, transaction_type, category, subcategory)
    return inserted


def dataframe_to_excel_bytes(sheets):
    output = BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for name, frame in sheets.items():
            frame = frame.map(lambda value: str(value) if isinstance(value, Decimal) else value)
            frame.to_excel(writer, index=False, sheet_name=name[:31])
    return output.getvalue()


def report_already_sent(report_month, delivery_type, recipient):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        SELECT COUNT(*)
        FROM report_delivery_log
        WHERE report_month = ? AND delivery_type = ? AND recipient = ?
    """, (report_month, delivery_type, recipient))
    exists = cur.fetchone()[0] > 0
    conn.close()
    return exists


def log_report_delivery(report_month, delivery_type, recipient, status):
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""
        INSERT OR IGNORE INTO report_delivery_log
        (report_month, delivery_type, recipient, status, sent_at)
        VALUES (?, ?, ?, ?, ?)
    """, (report_month, delivery_type, recipient, status, _now()))
    conn.commit()
    conn.close()


def reset_runtime_data():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM classified_transactions")
    cur.execute("DELETE FROM transaction_memory")
    cur.execute("DELETE FROM statement_imports")
    cur.execute("DELETE FROM statement_balances")
    cur.execute("DELETE FROM report_delivery_log")
    conn.commit()
    conn.close()


def full_reset_database():
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("DELETE FROM classified_transactions")
    cur.execute("DELETE FROM transaction_memory")
    cur.execute("DELETE FROM statement_imports")
    cur.execute("DELETE FROM statement_balances")
    cur.execute("DELETE FROM report_delivery_log")
    cur.execute("DELETE FROM category_list")
    cur.execute("DELETE FROM account_list")
    cur.execute("DELETE FROM rates")
    conn.commit()
    conn.close()
