"""SQLite connection handling and schema creation.

All writes are funnelled through a single process-wide lock (see app.api)
so the acceptance order of competing requests is the single source of truth:
"所有竞争以接受先后为准".
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from typing import Iterator

DEFAULT_DB_PATH = os.environ.get(
    "OPEN_KITCHEN_DB", os.path.join(os.path.dirname(__file__), "..", "open_kitchen.db")
)

SCHEMA = """
PRAGMA foreign_keys = ON;

-- A kind of preparation batch (制备品类型), e.g. "base", "sauce".
-- Its fixed ingredient labels (固定成分标签) MUST appear on every pot of it.
CREATE TABLE IF NOT EXISTS prep_types (
    id           INTEGER PRIMARY KEY,
    name         TEXT NOT NULL UNIQUE,
    fixed_labels TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS menu_items (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT ''
);

-- A recipe line: a menu item requires qty portions of a prep type.
CREATE TABLE IF NOT EXISTS recipe_lines (
    id           INTEGER PRIMARY KEY,
    menu_item_id INTEGER NOT NULL REFERENCES menu_items(id),
    prep_type_id INTEGER NOT NULL REFERENCES prep_types(id),
    qty          INTEGER NOT NULL CHECK (qty > 0),
    UNIQUE (menu_item_id, prep_type_id)
);

CREATE TABLE IF NOT EXISTS customer_orders (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    customer    TEXT NOT NULL
);

-- A meal (餐) is one serving of a menu item inside an order.
CREATE TABLE IF NOT EXISTS meals (
    id           INTEGER PRIMARY KEY,
    order_id     INTEGER NOT NULL REFERENCES customer_orders(id),
    menu_item_id INTEGER NOT NULL REFERENCES menu_items(id),
    exclusions   TEXT NOT NULL DEFAULT '[]',  -- mutable until delivery
    status       TEXT NOT NULL DEFAULT 'open'  -- open | delivered
);

-- A pot (锅) batches portions of one prep type.
-- planned: not started, demands can be withdrawn;
-- active:  started, actual labels & qty locked, no retroactive change;
-- done:    completed, portions are handed out individually.
CREATE TABLE IF NOT EXISTS pots (
    id           INTEGER PRIMARY KEY,
    prep_type_id INTEGER NOT NULL REFERENCES prep_types(id),
    planned_qty  INTEGER NOT NULL CHECK (planned_qty > 0),
    status       TEXT NOT NULL DEFAULT 'planned', -- planned | active | done
    actual_qty   INTEGER,                        -- locked at start
    actual_labels TEXT,                          -- locked at start
    started_at   TEXT,
    completed_at TEXT
);

-- Demand claims against pots that have not started. When the pot starts,
-- claims are converted into real portion holds or released. A portion can be
-- reserved for one meal at a time; claims on planned capacity are the
-- not-yet-materialized counterpart.
CREATE TABLE IF NOT EXISTS reservations (
    id           INTEGER PRIMARY KEY,
    meal_id      INTEGER NOT NULL REFERENCES meals(id),
    pot_id       INTEGER NOT NULL REFERENCES pots(id),
    prep_type_id INTEGER NOT NULL REFERENCES prep_types(id),
    qty          INTEGER NOT NULL CHECK (qty > 0),
    UNIQUE (meal_id, pot_id)
);

-- Explicit withdrawals of a meal's demand from not-yet-started pots.
-- While a (meal, prep type) pair is marked here, the allocation engine must
-- not claim planned-pot capacity for it again until the customer re-requests.
-- Real portions of already-started pots are unaffected.
CREATE TABLE IF NOT EXISTS withdrawn_claims (
    meal_id      INTEGER NOT NULL REFERENCES meals(id),
    prep_type_id INTEGER NOT NULL REFERENCES prep_types(id),
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (meal_id, prep_type_id)
);

-- A single portion (份). Portions come into existence when a pot starts,
-- at which point quantity and labels are locked together.
-- state:
--   container = still in the common container (public pool) or reserved
--   loaded    = taken out of the common container and placed into a meal
--   discarded = written off, can never return
CREATE TABLE IF NOT EXISTS portions (
    id           INTEGER PRIMARY KEY,
    pot_id       INTEGER NOT NULL REFERENCES pots(id),
    seq          INTEGER NOT NULL,
    state        TEXT NOT NULL DEFAULT 'container'
                 CHECK (state IN ('container','loaded','discarded')),
    meal_id      INTEGER REFERENCES meals(id), -- holder: reservation or loader
    UNIQUE (pot_id, seq)
);

-- Immutable discard register. A portion already physically put into a meal
-- that becomes non-compliant can only be discarded, never put back.
CREATE TABLE IF NOT EXISTS discards (
    id         INTEGER PRIMARY KEY,
    portion_id INTEGER NOT NULL REFERENCES portions(id),
    meal_id    INTEGER NOT NULL REFERENCES meals(id),
    reason     TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or DEFAULT_DB_PATH
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # WAL keeps readers from blocking the serialized writer path.
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def dumps_labels(labels: list[str]) -> str:
    # Normalize so label sets compare deterministically.
    return json.dumps(sorted(set(labels)), ensure_ascii=False)


def loads_labels(value: str | None) -> list[str]:
    if not value:
        return []
    return json.loads(value)
