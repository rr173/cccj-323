"""Local simulated cashier service (独立运行、独立持久化).

Run it on its own port with its own SQLite file::

    OPEN_KITCHEN_CASHIER_DB=/tmp/cashier.db \\
        uvicorn app.cashier_main:app --port 8100

It only simulates charging by pickup number, charge/refund lookup and a full
refund in the original channel. There is no real payment integration.

Failure simulation is driven per request via the ``simulate`` object, so
unknown outcomes can be reproduced deliberately:

* ``{"charge_decline": true}``           -> explicit refusal, nothing booked;
* ``{"charge_drop_response": true}``     -> booked, response lost;
* ``{"charge_delay_seconds": 2}``        -> booked after a delay (lets other
  kitchen work proceed meanwhile);
* ``{"refund_drop_response": true}``     -> refund booked, response lost;
* ``{"refund_delay_seconds": 2}``        -> refund after a delay.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StrictInt


def _cashier_db_path() -> str:
    return os.environ.get(
        "OPEN_KITCHEN_CASHIER_DB",
        os.path.join(os.path.dirname(__file__), "..", "open_kitchen_cashier.db"),
    )


SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS charges (
    id              INTEGER PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,   -- one pickup number == one charge
    pickup_no       TEXT NOT NULL,
    order_id        INTEGER NOT NULL,
    amount_fen      INTEGER NOT NULL CHECK (amount_fen > 0),
    status          TEXT NOT NULL CHECK (status IN ('charged','declined')),
    decline_reason  TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS charge_meals (
    charge_id INTEGER NOT NULL REFERENCES charges(id),
    meal_id   INTEGER NOT NULL,
    PRIMARY KEY (charge_id, meal_id)
);

CREATE TABLE IF NOT EXISTS refunds (
    id              INTEGER PRIMARY KEY,
    charge_id       INTEGER NOT NULL UNIQUE REFERENCES charges(id),  -- full refund only
    idempotency_key TEXT NOT NULL UNIQUE,
    amount_fen      INTEGER NOT NULL CHECK (amount_fen > 0),
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_cashier_db_path(), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = connect()
    init_db(conn)
    app.state.db = conn
    yield
    conn.close()


app = FastAPI(
    title="Open Kitchen Simulated Cashier",
    version="1.0.0",
    description=(
        "Local simulation of a cashier: idempotent charge by pickup number, "
        "lookup, and full refund in the original channel. No real payment."
    ),
    lifespan=lifespan,
)


def get_conn():
    return app.state.db


class SimulateIn(BaseModel):
    # Strict: these hooks are for local verification only.
    charge_decline: bool = False
    charge_drop_response: bool = False
    charge_delay_seconds: float = Field(default=0, ge=0, le=30)
    decline_reason: str | None = None
    refund_drop_response: bool = False
    refund_delay_seconds: float = Field(default=0, ge=0, le=30)


class ChargeIn(BaseModel):
    idempotency_key: str = Field(min_length=1)
    pickup_no: str = Field(min_length=1)
    order_id: StrictInt
    meal_ids: list[StrictInt]
    amount_fen: StrictInt = Field(gt=0)
    simulate: SimulateIn = SimulateIn()


class RefundIn(BaseModel):
    charge_id: StrictInt
    idempotency_key: str = Field(min_length=1)
    simulate: SimulateIn = SimulateIn()


def _charge_payload(conn: sqlite3.Connection, charge: sqlite3.Row) -> dict[str, Any]:
    meals = [
        r["meal_id"]
        for r in conn.execute(
            "SELECT meal_id FROM charge_meals WHERE charge_id = ? ORDER BY meal_id",
            (charge["id"],),
        ).fetchall()
    ]
    return {
        "charge_id": charge["id"],
        "status": charge["status"],
        "pickup_no": charge["pickup_no"],
        "order_id": charge["order_id"],
        "meal_ids": meals,
        "amount_fen": charge["amount_fen"],
        "decline_reason": charge["decline_reason"],
        "created_at": charge["created_at"],
    }


def _refund_payload(conn: sqlite3.Connection, refund: sqlite3.Row) -> dict[str, Any]:
    charge = conn.execute(
        "SELECT * FROM charges WHERE id = ?", (refund["charge_id"],)
    ).fetchone()
    return {
        "refund_id": refund["id"],
        "charge_id": refund["charge_id"],
        "status": "refunded",
        "amount_fen": refund["amount_fen"],
        "pickup_no": charge["pickup_no"] if charge else None,
        "created_at": refund["created_at"],
    }


def _drop() -> None:
    """Book the fact, then lose the response."""
    raise HTTPException(
        status_code=503,
        detail="simulated dropped response: the request was booked but the "
        "reply was lost",
    )


@app.post("/charges", status_code=201, tags=["cashier"])
def create_charge(body: ChargeIn):
    # Strict idempotency by pickup number.
    normalized = sorted(body.meal_ids)
    if len(set(normalized)) != len(normalized):
        raise HTTPException(422, "meal ids must not repeat")
    if body.simulate.charge_delay_seconds:
        time.sleep(body.simulate.charge_delay_seconds)
    conn = get_conn()
    with conn:
        existing = conn.execute(
            "SELECT * FROM charges WHERE idempotency_key = ?",
            (body.idempotency_key,),
        ).fetchone()
        if existing is not None:
            if (
                existing["pickup_no"] != body.pickup_no
                or existing["amount_fen"] != body.amount_fen
                or existing["order_id"] != body.order_id
                or [
                    r["meal_id"]
                    for r in conn.execute(
                        "SELECT meal_id FROM charge_meals WHERE charge_id = ? "
                        "ORDER BY meal_id",
                        (existing["id"],),
                    )
                ]
                != normalized
            ):
                raise HTTPException(
                    409,
                    "idempotency key already used with different charge details",
                )
            # A repeated charge request returns the recorded outcome, even if
            # the first response was lost.
            if body.simulate.charge_drop_response:
                raise HTTPException(
                    503,
                    "simulated dropped response: charge already booked",
                )
            return JSONResponse(_charge_payload(conn, existing), status_code=200)

        if body.simulate.charge_decline:
            cur = conn.execute(
                "INSERT INTO charges "
                "(idempotency_key, pickup_no, order_id, amount_fen, status, "
                "decline_reason) VALUES (?, ?, ?, ?, 'declined', ?)",
                (
                    body.idempotency_key,
                    body.pickup_no,
                    body.order_id,
                    body.amount_fen,
                    body.simulate.decline_reason or "simulated decline",
                ),
            )
            charge = conn.execute(
                "SELECT * FROM charges WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            payload = _charge_payload(conn, charge)
        else:
            cur = conn.execute(
                "INSERT INTO charges "
                "(idempotency_key, pickup_no, order_id, amount_fen, status) "
                "VALUES (?, ?, ?, ?, 'charged')",
                (
                    body.idempotency_key,
                    body.pickup_no,
                    body.order_id,
                    body.amount_fen,
                ),
            )
            charge_id = cur.lastrowid
            for meal_id in normalized:
                conn.execute(
                    "INSERT INTO charge_meals (charge_id, meal_id) VALUES (?, ?)",
                    (charge_id, meal_id),
                )
            charge = conn.execute(
                "SELECT * FROM charges WHERE id = ?", (charge_id,)
            ).fetchone()
            payload = _charge_payload(conn, charge)

    if body.simulate.charge_drop_response:
        raise HTTPException(
            503,
            "simulated dropped response: the charge was booked but the reply "
            "was lost",
        )
    if payload["status"] == "declined":
        # Explicit refusal is a definite answer (HTTP 402) carrying the reason.
        return JSONResponse(payload, status_code=402)
    return JSONResponse(payload, status_code=201)


@app.get("/charges/{charge_id}", tags=["cashier"])
def get_charge(charge_id: int):
    conn = get_conn()
    charge = conn.execute(
        "SELECT * FROM charges WHERE id = ?", (charge_id,)
    ).fetchone()
    if charge is None:
        raise HTTPException(404, "charge not found")
    return _charge_payload(conn, charge)


@app.get("/charges/by-key/{idempotency_key}", tags=["cashier"])
def get_charge_by_key(idempotency_key: str):
    conn = get_conn()
    charge = conn.execute(
        "SELECT * FROM charges WHERE idempotency_key = ?", (idempotency_key,)
    ).fetchone()
    if charge is None:
        raise HTTPException(404, "charge not found")
    return _charge_payload(conn, charge)


@app.post("/refunds", status_code=201, tags=["cashier"])
def create_refund(body: RefundIn):
    if body.simulate.refund_delay_seconds:
        time.sleep(body.simulate.refund_delay_seconds)
    conn = get_conn()
    already = False
    with conn:
        charge = conn.execute(
            "SELECT * FROM charges WHERE id = ?", (body.charge_id,)
        ).fetchone()
        if charge is None:
            raise HTTPException(404, "charge not found")
        if charge["status"] != "charged":
            raise HTTPException(409, "a declined charge cannot be refunded")
        existing = conn.execute(
            "SELECT * FROM refunds WHERE charge_id = ? OR idempotency_key = ?",
            (body.charge_id, body.idempotency_key),
        ).fetchone()
        if existing is not None:
            if existing["charge_id"] != body.charge_id:
                raise HTTPException(409, "idempotency key used for another refund")
            # Already refunded: report the recorded refund (full, original
            # channel) instead of refunding twice.
            payload = _refund_payload(conn, existing)
            already = True
        else:
            # Full refund only: the whole charge amount, on the same charge.
            cur = conn.execute(
                "INSERT INTO refunds (charge_id, idempotency_key, amount_fen) "
                "VALUES (?, ?, ?)",
                (body.charge_id, body.idempotency_key, charge["amount_fen"]),
            )
            refund = conn.execute(
                "SELECT * FROM refunds WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            payload = _refund_payload(conn, refund)

    if already:
        return JSONResponse(payload, status_code=200)
    # Committed (``with conn`` exited) before the response is lost.
    if body.simulate.refund_drop_response:
        raise HTTPException(
            503,
            "simulated dropped response: the refund was booked but the reply "
            "was lost",
        )
    return JSONResponse(payload, status_code=201)


@app.get("/refunds/{refund_id}", tags=["cashier"])
def get_refund(refund_id: int):
    conn = get_conn()
    refund = conn.execute(
        "SELECT * FROM refunds WHERE id = ?", (refund_id,)
    ).fetchone()
    if refund is None:
        raise HTTPException(404, "refund not found")
    return _refund_payload(conn, refund)


@app.get("/refunds/by-charge/{charge_id}", tags=["cashier"])
def get_refund_by_charge(charge_id: int):
    conn = get_conn()
    refund = conn.execute(
        "SELECT * FROM refunds WHERE charge_id = ?", (charge_id,)
    ).fetchone()
    if refund is None:
        raise HTTPException(404, "refund not found")
    return _refund_payload(conn, refund)


@app.get("/health", tags=["meta"])
def health():
    return {"status": "ok", "mode": "simulated_cashier", "real_payment": False}
