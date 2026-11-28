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


def default_db_path() -> str:
    """Resolve the kitchen database path at call time.

    Reading the environment here (instead of at import time) keeps tests and
    restarts isolated: each process / TestClient lifespan can point at its own
    file.
    """
    return os.environ.get(
        "OPEN_KITCHEN_DB", os.path.join(os.path.dirname(__file__), "..", "open_kitchen.db")
    )


# Backwards-compatible module constant. Application code uses
# ``default_db_path()`` so it always observes the current environment.
DEFAULT_DB_PATH = default_db_path()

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
--   invested  = put into another pot as a real ingredient; can never be
--               reserved, loaded or invested again
CREATE TABLE IF NOT EXISTS portions (
    id           INTEGER PRIMARY KEY,
    pot_id       INTEGER NOT NULL REFERENCES pots(id),
    seq          INTEGER NOT NULL,
    state        TEXT NOT NULL DEFAULT 'container'
                 CHECK (state IN ('container','loaded','discarded','invested')),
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

-- A goods-received batch (收货批次): a unique batch number with a positive
-- integer quantity booked into the kitchen at receiving time.
CREATE TABLE IF NOT EXISTS batches (
    id          INTEGER PRIMARY KEY,
    batch_no    TEXT NOT NULL UNIQUE,
    qty_received INTEGER NOT NULL CHECK (qty_received > 0),
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- Batch material actually declared on a pot start: how many units of this
-- received batch went into that pot. Immutable once the start is accepted.
CREATE TABLE IF NOT EXISTS pot_batch_inputs (
    id       INTEGER PRIMARY KEY,
    pot_id   INTEGER NOT NULL REFERENCES pots(id),
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    qty      INTEGER NOT NULL CHECK (qty > 0),
    UNIQUE (pot_id, batch_id)
);

-- Whole portions actually taken from another completed pot and put into this
-- pot at start. The source portion becomes 'invested' and is consumed forever.
CREATE TABLE IF NOT EXISTS pot_portion_inputs (
    id                INTEGER PRIMARY KEY,
    pot_id            INTEGER NOT NULL REFERENCES pots(id),
    source_portion_id INTEGER NOT NULL UNIQUE REFERENCES portions(id)
);

-- A quarantine order (隔离单) against one received batch. A batch may carry
-- several independent orders; lifting one never lifts the others. The
-- quarantine state is active while every active order stays open.
CREATE TABLE IF NOT EXISTS quarantine_orders (
    id          INTEGER PRIMARY KEY,
    batch_id    INTEGER NOT NULL REFERENCES batches(id),
    status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open','lifted')),
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    lifted_at   TEXT
);

-- Immutable snapshot of the trace computed when a quarantine order opened.
-- Later deliveries or lifts must never rewrite these rows.
-- verdict: hit   = the pot/portion provably contains the quarantined batch;
--          unknown = no proven hit, but the facts include unregistered
--                    sources, so containment cannot be decided.
CREATE TABLE IF NOT EXISTS quarantine_snapshot_pots (
    id          INTEGER PRIMARY KEY,
    order_id    INTEGER NOT NULL REFERENCES quarantine_orders(id),
    pot_id      INTEGER NOT NULL REFERENCES pots(id),
    verdict     TEXT NOT NULL CHECK (verdict IN ('hit','unknown'))
);

CREATE TABLE IF NOT EXISTS quarantine_snapshot_receipts (
    id            INTEGER PRIMARY KEY,
    order_id      INTEGER NOT NULL REFERENCES quarantine_orders(id),
    meal_id       INTEGER NOT NULL REFERENCES meals(id),
    verdict       TEXT NOT NULL CHECK (verdict IN ('hit','unknown'))
);

CREATE TABLE IF NOT EXISTS quarantine_snapshot_receipt_portions (
    id           INTEGER PRIMARY KEY,
    snapshot_id  INTEGER NOT NULL
                 REFERENCES quarantine_snapshot_receipts(id),
    portion_id   INTEGER NOT NULL REFERENCES portions(id)
);

-- ------------------------------------------------------------------------- #
-- Simulated cashier settlement (模拟收费取餐)
-- ------------------------------------------------------------------------- #

-- Per-order charging mode, chosen once at order creation. An order without a
-- mode keeps the legacy, unpaid delivery endpoints.
CREATE TABLE IF NOT EXISTS order_billing (
    order_id     INTEGER PRIMARY KEY REFERENCES customer_orders(id),
    charge_mode  TEXT NOT NULL CHECK (charge_mode IN ('per_meal')),
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- Immutable registered price for one meal, in integer fen (分). Prices are
-- written when a charged order is created and can never change afterwards.
CREATE TABLE IF NOT EXISTS meal_prices (
    meal_id      INTEGER PRIMARY KEY REFERENCES meals(id),
    price_fen    INTEGER NOT NULL CHECK (price_fen > 0),
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- A pickup settlement (取餐单), idempotent by its pickup number. Its seq is
-- allocated in intent-acceptance order and decides the winner when requests
-- overlap on meals.
-- state machine (charge/refund outcome is only ever a *confirmed* fact):
--   intent           recorded locally, not yet sent to the cashier
--   pending_charge   charge request in flight / outcome unknown
--   held             cashier confirmed the charge (funds held)
--   delivered        whole group delivered, mock pickup receipt issued
--   refund_pending   charge confirmed but the group cannot be delivered
--   refunded         cashier confirmed the full refund; nothing delivered
--   declined         cashier explicitly refused; nothing charged, nothing delivered
CREATE TABLE IF NOT EXISTS pickup_settlements (
    id             INTEGER PRIMARY KEY,
    seq            INTEGER NOT NULL UNIQUE,  -- acceptance order for contention
    pickup_no      TEXT NOT NULL UNIQUE,
    order_id       INTEGER NOT NULL REFERENCES customer_orders(id),
    state          TEXT NOT NULL DEFAULT 'intent' CHECK (state IN (
                       'intent','pending_charge','held',
                       'delivered','refund_pending','refunded','declined')),
    amount_fen     INTEGER NOT NULL CHECK (amount_fen > 0),
    charge_ref     TEXT,
    refund_ref     TEXT,
    failure_reason TEXT,
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

-- Exactly the meal numbers submitted for one pickup settlement. Order is not
-- significant; the set of meal numbers is frozen after the first submission.
CREATE TABLE IF NOT EXISTS pickup_settlement_meals (
    settlement_id  INTEGER NOT NULL REFERENCES pickup_settlements(id),
    meal_id        INTEGER NOT NULL REFERENCES meals(id),
    registered_price_fen INTEGER NOT NULL CHECK (registered_price_fen > 0),
    delivered      INTEGER NOT NULL DEFAULT 0 CHECK (delivered IN (0,1)),
    delivery_receipt TEXT,
    UNIQUE (settlement_id, meal_id)
);

-- Simulated pickup receipt. Written only when the whole group was delivered;
-- one successful pickup receipt is the sole claim on its meals. Overlap
-- between different pickup numbers is settled by acceptance order (seq):
-- the losing settlement must be fully refunded and leave no meal delivered.
CREATE TABLE IF NOT EXISTS pickup_receipts (
    id             INTEGER PRIMARY KEY,
    settlement_id  INTEGER NOT NULL UNIQUE REFERENCES pickup_settlements(id),
    pickup_no      TEXT NOT NULL,
    order_id       INTEGER NOT NULL REFERENCES customer_orders(id),
    amount_fen     INTEGER NOT NULL CHECK (amount_fen > 0),
    created_at     TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS pickup_receipt_meals (
    receipt_id      INTEGER NOT NULL REFERENCES pickup_receipts(id),
    meal_id         INTEGER NOT NULL REFERENCES meals(id),
    delivery_receipt TEXT NOT NULL,
    PRIMARY KEY (receipt_id, meal_id)
);
"""

# Portion states added after the first release. Databases created by an older
# build carry a CHECK constraint without 'invested', so rebuild the table once.
_MIGRATIONS = [
    (
        "portions",
        """
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = 'portions'
          AND sql NOT LIKE '%invested%'
        """,
        """
        PRAGMA foreign_keys = OFF;
        CREATE TABLE portions_new (
            id           INTEGER PRIMARY KEY,
            pot_id       INTEGER NOT NULL REFERENCES pots(id),
            seq          INTEGER NOT NULL,
            state        TEXT NOT NULL DEFAULT 'container'
                         CHECK (state IN ('container','loaded','discarded','invested')),
            meal_id      INTEGER REFERENCES meals(id),
            UNIQUE (pot_id, seq)
        );
        INSERT INTO portions_new (id, pot_id, seq, state, meal_id)
        SELECT id, pot_id, seq, state, meal_id FROM portions;
        DROP TABLE portions;
        ALTER TABLE portions_new RENAME TO portions;
        PRAGMA foreign_keys = ON;
        """,
    ),
]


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
    # Run table-shape migrations first so the main schema script only has to
    # create the tables that do not exist yet.
    for _table, probe, script in _MIGRATIONS:
        if conn.execute(probe).fetchone() is not None:
            conn.executescript(script)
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


@contextmanager
def savepoint(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Atomic sub-operation inside the serialized request.

    The global request lock already prevents inter-request races; this only
    guarantees that a multi-step mutation either lands completely or leaves
    the connection's pending transaction untouched on a domain failure.
    """
    conn.execute("SAVEPOINT sp_domain")
    try:
        yield conn
        conn.execute("RELEASE SAVEPOINT sp_domain")
    except Exception:
        conn.execute("ROLLBACK TO SAVEPOINT sp_domain")
        conn.execute("RELEASE SAVEPOINT sp_domain")
        raise


def dumps_labels(labels: list[str]) -> str:
    # Normalize so label sets compare deterministically.
    return json.dumps(sorted(set(labels)), ensure_ascii=False)


def loads_labels(value: str | None) -> list[str]:
    if not value:
        return []
    return json.loads(value)
