"""FastAPI application for the open kitchen.

The service is a simulation: receipts are mock receipts and the API only
records ingredient labels and exclusion requests. It never gives dietary
safety advice.

Concurrency: one process-wide RLock serializes every mutating request, so
contention is resolved purely by request acceptance order. Reads use the same
lock to observe a consistent snapshot.
"""
from __future__ import annotations

import functools
import json
import threading
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import services
from .database import DEFAULT_DB_PATH, connect, init_db
from .schemas import (
    BatchIn,
    DiscardIn,
    ExclusionsIn,
    LoadIn,
    MenuItemIn,
    OrderIn,
    PotPlanIn,
    PotStartIn,
    PrepTypeIn,
    WithdrawIn,
)

# One process-wide lock serializes every mutating request so contention is
# resolved purely by acceptance order. It must wrap whole endpoint functions
# (not a yielding dependency): anyio may run the enter/exit of a sync
# generator dependency on different worker threads, and a threading lock is
# thread-bound, which would make release fail and deadlock the app.
write_lock = threading.RLock()


def serialized(func):
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        with write_lock:
            return func(*args, **kwargs)

    return wrapper


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = connect(DEFAULT_DB_PATH)
    init_db(conn)
    app.state.db = conn
    yield
    conn.close()


app = FastAPI(
    title="Open Kitchen API",
    version="1.0.0",
    description=(
        "Simulation backend for an open kitchen. All receipts are mock receipts. "
        "The system tracks preparation batches, pots, portions and label "
        "exclusions; it does NOT provide dietary safety advice."
    ),
    lifespan=lifespan,
)


def get_conn(request: Request):
    return request.app.state.db


@app.exception_handler(services.DomainError)
async def domain_error_handler(request: Request, exc: services.DomainError):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


# --------------------------------------------------------------------------- #
# catalog
# --------------------------------------------------------------------------- #

@app.post("/prep-types", status_code=201, tags=["catalog"])
@serialized
def create_prep_type(body: PrepTypeIn, conn=Depends(get_conn)):
    return services.create_prep_type(conn, body.name, body.fixed_labels)


@app.get("/prep-types", tags=["catalog"])
@serialized
def list_prep_types(conn=Depends(get_conn)):
    rows = conn.execute("SELECT id, name, fixed_labels FROM prep_types ORDER BY id").fetchall()
    return [
        {"id": r["id"], "name": r["name"], "fixed_labels": json.loads(r["fixed_labels"])}
        for r in rows
    ]


@app.post("/menu-items", status_code=201, tags=["catalog"])
@serialized
def create_menu_item(body: MenuItemIn, conn=Depends(get_conn)):
    return services.create_menu_item(
        conn, body.name, body.description, [line.model_dump() for line in body.recipe]
    )


@app.get("/menu-items/{menu_item_id}", tags=["catalog"])
@serialized
def get_menu_item(menu_item_id: int, conn=Depends(get_conn)):
    try:
        return services.get_menu_item(conn, menu_item_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


# --------------------------------------------------------------------------- #
# orders & meals (customer side)
# --------------------------------------------------------------------------- #

@app.post("/orders", status_code=201, tags=["orders"])
@serialized
def place_order(body: OrderIn, conn=Depends(get_conn)):
    try:
        return services.place_order(
            conn, body.customer, [item.model_dump() for item in body.items]
        )
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.get("/orders/{order_id}", tags=["orders"])
@serialized
def get_order(order_id: int, conn=Depends(get_conn)):
    try:
        return services.get_order(conn, order_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.get("/meals/{meal_id}", tags=["meals"])
@serialized
def get_meal(meal_id: int, conn=Depends(get_conn)):
    try:
        return services.get_meal_detail(conn, meal_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.put("/meals/{meal_id}/exclusions", tags=["meals"])
@serialized
def update_exclusions(meal_id: int, body: ExclusionsIn, conn=Depends(get_conn)):
    try:
        return services.update_exclusions(conn, meal_id, body.exclusions)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.post("/meals/{meal_id}/withdraw", tags=["meals"])
@serialized
def withdraw_demand(meal_id: int, body: WithdrawIn, conn=Depends(get_conn)):
    try:
        return services.withdraw_demand(conn, meal_id, body.prep_type_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.post("/meals/{meal_id}/rerequest", tags=["meals"])
@serialized
def rerequest_demand(meal_id: int, body: WithdrawIn, conn=Depends(get_conn)):
    try:
        return services.rerequest_demand(conn, meal_id, body.prep_type_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.post("/meals/{meal_id}/load", tags=["meals"])
@serialized
def load_portion(meal_id: int, body: LoadIn, conn=Depends(get_conn)):
    try:
        return services.load_portion(
            conn, meal_id, portion_id=body.portion_id, prep_type_id=body.prep_type_id
        )
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.post("/meals/{meal_id}/deliver", tags=["meals"])
@serialized
def deliver_meal(meal_id: int, conn=Depends(get_conn)):
    try:
        return services.deliver_meal(conn, meal_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


# --------------------------------------------------------------------------- #
# pots (kitchen side)
# --------------------------------------------------------------------------- #

@app.post("/pots", status_code=201, tags=["pots"])
@serialized
def plan_pot(body: PotPlanIn, conn=Depends(get_conn)):
    try:
        return services.plan_pot(conn, body.prep_type_id, body.planned_qty)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.post("/pots/{pot_id}/start", tags=["pots"])
@serialized
def start_pot(pot_id: int, body: PotStartIn, conn=Depends(get_conn)):
    try:
        return services.start_pot(
            conn,
            pot_id,
            body.actual_labels,
            body.actual_qty,
            batch_inputs=[line.model_dump() for line in body.batch_inputs],
            portion_inputs=[line.model_dump() for line in body.portion_inputs],
        )
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.post("/pots/{pot_id}/complete", tags=["pots"])
@serialized
def complete_pot(pot_id: int, conn=Depends(get_conn)):
    try:
        return services.complete_pot(conn, pot_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.get("/pots", tags=["pots"])
@serialized
def list_pots(conn=Depends(get_conn)):
    return services.list_pots(conn)


@app.get("/pots/{pot_id}", tags=["pots"])
@serialized
def get_pot(pot_id: int, conn=Depends(get_conn)):
    try:
        return services.get_pot_detail(conn, pot_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.get("/pots/{pot_id}/unallocated", tags=["pots"])
@serialized
def pot_unallocated(pot_id: int, conn=Depends(get_conn)):
    """View unallocated portions / free planned capacity of a pot."""
    try:
        detail = services.get_pot_detail(conn, pot_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    return {
        "pot_id": pot_id,
        "status": detail["status"],
        "unallocated": detail["unallocated"],
        "unallocated_portion_ids": detail["unallocated_portion_ids"],
    }


@app.post("/portions/{portion_id}/discard", tags=["pots"])
@serialized
def discard_portion(portion_id: int, body: DiscardIn, conn=Depends(get_conn)):
    try:
        return services.discard_portion(conn, portion_id, body.reason)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


# --------------------------------------------------------------------------- #
# received batches & quarantine (kitchen side)
# --------------------------------------------------------------------------- #

@app.post("/batches", status_code=201, tags=["batches"])
@serialized
def receive_batch(body: BatchIn, conn=Depends(get_conn)):
    try:
        return services.receive_batch(conn, body.batch_no, body.qty_received)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.get("/batches", tags=["batches"])
@serialized
def list_batches(conn=Depends(get_conn)):
    return services.list_batches(conn)


@app.get("/batches/{batch_id}", tags=["batches"])
@serialized
def get_batch(batch_id: int, conn=Depends(get_conn)):
    try:
        return services.get_batch_detail(conn, batch_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.post("/batches/{batch_id}/quarantine", status_code=201, tags=["quarantine"])
@serialized
def open_quarantine(batch_id: int, conn=Depends(get_conn)):
    try:
        return services.open_quarantine(conn, batch_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.post("/quarantine-orders/{order_id}/lift", tags=["quarantine"])
@serialized
def lift_quarantine(order_id: int, conn=Depends(get_conn)):
    try:
        return services.lift_quarantine(conn, order_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.get("/quarantine-orders", tags=["quarantine"])
@serialized
def list_quarantine_orders(conn=Depends(get_conn)):
    return services.list_quarantine_orders(conn)


@app.get("/quarantine-orders/{order_id}", tags=["quarantine"])
@serialized
def get_quarantine_order(order_id: int, conn=Depends(get_conn)):
    try:
        return services.get_quarantine_order(conn, order_id)
    except services.DomainError as e:
        raise HTTPException(e.status_code, e.detail)


@app.get("/health", tags=["meta"])
def health():
    return {"status": "ok", "mode": "simulation", "dietary_advice": False}
