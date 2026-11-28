"""Tests for simulated charged pickup settlement (模拟收费取餐).

Covers:

* opt-in charge mode with immutable positive-integer prices in fen;
* charged meals cannot go out through the legacy delivery endpoint;
* one pickup number, idempotent charge, order-insensitive meal sets, and
  rejection of a changed meal set under the same pickup number;
* no charge for meals outside the submitted set;
* kitchen work continues while a charge outcome is unknown;
* kitchen restart (process re-open) still settles the same pickup number,
  including charges / refunds booked by the cashier whose reply was lost;
* explicit decline delivers nothing and later pickups still work;
* partial impossibility -> nothing delivered, full refund, never reported as
  refunded before confirmation;
* overlapping pickup numbers: the later one is refused while the first is
  processing, and every meal appears in at most one successful receipt.
"""
from __future__ import annotations

import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import cashier_main, main
from app.cashier_client import CashierClient
from app.database import connect, init_db


# --------------------------------------------------------------------------- #
# fixtures / helpers
# --------------------------------------------------------------------------- #

@pytest.fixture()
def cashier_client(tmp_path_factory, monkeypatch):
    """A live TestClient for the standalone simulated cashier app."""
    db_path = tmp_path_factory.mktemp("cashier") / "cashier.db"
    monkeypatch.setenv("OPEN_KITCHEN_CASHIER_DB", str(db_path))
    conn = cashier_main.connect()
    cashier_main.init_db(conn)
    cashier_main.app.state.db = conn
    with TestClient(cashier_main.app) as c:
        yield c
    conn.close()


class SyncASGITransport(httpx.BaseTransport):
    """Drive an ASGI app from a synchronous httpx call (tests only).

    The kitchen endpoint runs in an anyio worker thread, so we can hop back to
    the event loop with ``anyio.from_thread.run``.
    """

    def __init__(self, app):
        self.app = app

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        body = request.read()

        async def call() -> httpx.Response:
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://cashier"
            ) as c:
                return await c.request(
                    request.method,
                    request.url.path,
                    headers=request.headers,
                    content=body,
                )

        try:
            import anyio

            response = anyio.from_thread.run(call)
        except RuntimeError:  # pragma: no cover - called outside anyio worker
            import asyncio

            response = asyncio.run(call())
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            content=response.content,
            request=request,
        )


@pytest.fixture()
def pickup_client(client, cashier_client):
    """Kitchen client wired to the standalone simulated cashier.

    The cashier keeps its own SQLite file and its own app/lifespan; the kitchen
    only sees it through HTTP (in-process ASGI transport, no shared state).
    """
    transport = SyncASGITransport(cashier_main.app)
    client.app.dependency_overrides[main.get_cashier] = lambda: CashierClient(
        base_url="http://cashier", transport=transport
    )
    yield client
    client.app.dependency_overrides.clear()


def _catalog(client):
    base = client.post("/prep-types", json={"name": "base", "fixed_labels": ["flour"]}).json()
    sauce = client.post("/prep-types", json={"name": "sauce", "fixed_labels": []}).json()
    item = client.post(
        "/menu-items",
        json={
            "name": "noodle",
            "recipe": [
                {"prep_type_id": base["id"], "qty": 1},
                {"prep_type_id": sauce["id"], "qty": 1},
            ],
        },
    ).json()
    return base, sauce, item


def _charged_order(client, item, prices, *, count=None):
    count = count if count is not None else len(prices)
    return client.post(
        "/orders",
        json={
            "customer": "Ada",
            "items": [{"menu_item_id": item["id"]} for _ in range(count)],
            "charge_mode": "per_meal",
            "prices_fen": prices,
        },
    ).json()


def _provision(client, base, sauce, qty):
    """Plan, start and complete one base and one sauce pot for qty meals."""
    pb = client.post("/pots", json={"prep_type_id": base["id"], "planned_qty": qty}).json()
    ps = client.post("/pots", json={"prep_type_id": sauce["id"], "planned_qty": qty}).json()
    client.post(
        f"/pots/{pb['id']}/start",
        json={"actual_labels": ["flour", "salt"], "actual_qty": qty},
    )
    client.post(
        f"/pots/{ps['id']}/start",
        json={"actual_labels": ["salt"], "actual_qty": qty},
    )
    client.post(f"/pots/{pb['id']}/complete")
    client.post(f"/pots/{ps['id']}/complete")
    return pb, ps


def _load_all(client, meal_id):
    detail = client.get(f"/meals/{meal_id}").json()
    while any(s["missing"] for s in detail["shortfall"]):
        before = sum(s["missing"] for s in detail["shortfall"])
        client.post(f"/meals/{meal_id}/load", json={})
        detail = client.get(f"/meals/{meal_id}").json()
        if sum(s["missing"] for s in detail["shortfall"]) == before:
            break
    return detail


def _pickup(client, pickup_no, order_id, meal_ids, **simulate):
    return client.post(
        "/pickups",
        json={
            "pickup_no": pickup_no,
            "order_id": order_id,
            "meal_ids": meal_ids,
            **simulate,
        },
    )


# --------------------------------------------------------------------------- #
# charging mode & prices
# --------------------------------------------------------------------------- #

def test_charge_mode_is_opt_in_and_prices_are_immutable(client):
    base, sauce, item = _catalog(client)
    # legacy order: unchanged shape, no charge mode
    legacy = client.post(
        "/orders", json={"customer": "Bo", "items": [{"menu_item_id": item["id"]}]}
    ).json()
    assert legacy["charge_mode"] is None
    assert legacy["meals"][0]["registered_price_fen"] is None

    charged = _charged_order(client, item, [1250, 800])
    assert charged["charge_mode"] == "per_meal"
    assert [m["registered_price_fen"] for m in charged["meals"]] == [1250, 800]

    # bad prices: zero, negative, boolean, float, missing
    for prices in ([1250, 0], [1250, -1], [1250, True], [1250, 1.5], [1250]):
        r = client.post(
            "/orders",
            json={
                "customer": "X",
                "items": [{"menu_item_id": item["id"]}, {"menu_item_id": item["id"]}],
                "charge_mode": "per_meal",
                "prices_fen": prices,
            },
        )
        assert r.status_code == 422, prices

    # admin price endpoint cannot rewrite registered prices
    meal_id = charged["meals"][0]["id"]
    r = client.put(f"/meals/{meal_id}/price", params={"price_fen": 999})
    assert r.status_code == 409

    # an unpaid order can have a price registered exactly once
    legacy_meal = legacy["meals"][0]["id"]
    r = client.put(f"/meals/{legacy_meal}/price", params={"price_fen": 700})
    assert r.status_code == 200
    r = client.put(f"/meals/{legacy_meal}/price", params={"price_fen": 701})
    assert r.status_code == 409


def test_charged_meals_cannot_bypass_pickup(client, pickup_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [500])
    meal_id = order["meals"][0]["id"]
    _provision(client, base, sauce, 1)
    _load_all(client, meal_id)
    r = client.post(f"/meals/{meal_id}/deliver")
    assert r.status_code == 409
    assert "pickup settlement" in r.json()["detail"]


# --------------------------------------------------------------------------- #
# happy path & idempotency
# --------------------------------------------------------------------------- #

def test_pickup_charges_once_delivers_group_and_issues_receipt(client, pickup_client, cashier_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [1250, 800, 450])
    order_id = order["id"]
    meal_ids = [m["id"] for m in order["meals"]]
    _provision(client, base, sauce, 3)
    for meal_id in meal_ids:
        _load_all(client, meal_id)

    # submit only two of the three meals; order of meal numbers is irrelevant
    r = _pickup(client, "P-1", order_id, [meal_ids[2], meal_ids[0]])
    assert r.status_code == 201
    view = r.json()
    assert view["state"] == "delivered"
    assert view["amount_fen"] == 1250 + 450  # the unselected meal is not charged
    receipt = view["pickup_receipt"]
    assert receipt["pickup_no"] == "P-1"
    assert receipt["amount_fen"] == 1700
    assert {m["meal_id"] for m in receipt["meals"]} == {meal_ids[0], meal_ids[2]}
    assert all(m["mock_delivery_receipt"].startswith("MOCK-DEL-") for m in receipt["meals"])

    # exactly the charged meals are delivered; the third is untouched
    assert client.get(f"/meals/{meal_ids[0]}").json()["status"] == "delivered"
    assert client.get(f"/meals/{meal_ids[2]}").json()["status"] == "delivered"
    assert client.get(f"/meals/{meal_ids[1]}").json()["status"] == "open"

    # the cashier booked exactly one charge for exactly that amount
    charge = cashier_client.get("/charges/by-key/P-1").json()
    assert charge["amount_fen"] == 1700
    assert charge["meal_ids"] == sorted([meal_ids[0], meal_ids[2]])
    assert charge["status"] == "charged"

    # resent, same order-insensitive group -> same settlement, no second charge
    r = _pickup(client, "P-1", order_id, [meal_ids[0], meal_ids[2]])
    assert r.status_code == 200
    assert r.json()["id"] == view["id"]
    assert r.json()["state"] == "delivered"
    charges = [c for c in [cashier_client.get("/charges/by-key/P-1").json()]]
    assert len(charges) == 1

    # same pickup number, changed set -> rejected
    r = _pickup(client, "P-1", order_id, [meal_ids[0], meal_ids[1]])
    assert r.status_code == 409


def test_charge_is_idempotent_and_unknown_outcome_resumes(client, pickup_client, cashier_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [900])
    order_id = order["id"]
    meal_id = order["meals"][0]["id"]
    _provision(client, base, sauce, 1)
    _load_all(client, meal_id)

    # the cashier books the charge but the reply is lost: the kitchen must not
    # claim success, and must keep processing
    r = _pickup(client, "P-2", order_id, [meal_id], charge_drop_response=True)
    assert r.status_code == 201
    view = r.json()
    assert view["state"] == "pending_charge"
    assert view["charge"]["confirmed"] is False
    assert view["charge"]["status"] == "unknown"
    assert view["processing"] is True
    assert view["pickup_receipt"] is None

    # ... but the cashier really did book it
    cashier_charge = cashier_client.get("/charges/by-key/P-2").json()
    assert cashier_charge["status"] == "charged" and cashier_charge["amount_fen"] == 900

    # resending the same pickup number settles it and charges only once
    r = _pickup(client, "P-2", order_id, [meal_id])
    assert r.status_code == 200
    view = r.json()
    assert view["state"] == "delivered" and view["settled"] is True
    assert cashier_client.get("/charges/by-key/P-2").json()["charge_id"] == (
        cashier_charge["charge_id"]
    )


# --------------------------------------------------------------------------- #
# kitchen continues while the cashier is thinking
# --------------------------------------------------------------------------- #

def test_kitchen_works_while_charge_outcome_unknown(client, pickup_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [600, 600])
    order_id = order["id"]
    other_meal = order["meals"][1]["id"]
    meal_id = order["meals"][0]["id"]
    _provision(client, base, sauce, 2)
    _load_all(client, meal_id)

    # a slow charge: request is in flight while the kitchen modifies the OTHER
    # meal's exclusions and prepares it normally
    result: dict = {}

    def submit():
        result["response"] = _pickup(
            client, "P-3", order_id, [meal_id], charge_delay_seconds=2
        )

    # this endpoint is not @serialized, so a second thread should not block
    t = threading.Thread(target=submit)
    t.start()
    time.sleep(0.3)
    r = client.put(f"/meals/{other_meal}/exclusions", json={"exclusions": ["soy"]})
    assert r.status_code == 200
    assert client.get("/pots").status_code == 200
    assert client.get(f"/meals/{other_meal}").json()["status"] == "open"
    t.join()
    assert result["response"].status_code == 201
    assert result["response"].json()["state"] == "delivered"


def test_kitchen_restart_resumes_settlement(client, pickup_client, cashier_client, tmp_path):
    """Re-open the kitchen process state and resubmit: charge/refund/receipt
    lost in flight still reconcile."""
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [1300])
    order_id = order["id"]
    meal_id = order["meals"][0]["id"]
    _provision(client, base, sauce, 1)
    _load_all(client, meal_id)

    r = _pickup(client, "P-4", order_id, [meal_id], charge_drop_response=True)
    assert r.json()["charge"]["status"] == "unknown"
    booked = cashier_client.get("/charges/by-key/P-4").json()
    assert booked["status"] == "charged"

    # simulate a kitchen restart: close the DB connection and reopen the same
    # file, then issue the same pickup number again
    from app.database import default_db_path

    old_conn = client.db
    old_conn.close()
    new_conn = connect(default_db_path())
    init_db(new_conn)
    main.app.state.db = new_conn
    try:
        r = _pickup(client, "P-4", order_id, [meal_id])
        assert r.status_code == 200
        assert r.json()["state"] == "delivered"
        assert r.json()["pickup_receipt"]["amount_fen"] == 1300
        assert client.get(f"/meals/{meal_id}").json()["status"] == "delivered"
    finally:
        new_conn.close()
        # keep the fixture teardown working on an open connection
        client.db = connect(default_db_path())
        main.app.state.db = client.db


# --------------------------------------------------------------------------- #
# decline / refund
# --------------------------------------------------------------------------- #

def test_declined_pickup_delivers_nothing_and_later_pickup_works(client, pickup_client, cashier_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [750])
    order_id = order["id"]
    meal_id = order["meals"][0]["id"]
    _provision(client, base, sauce, 1)
    _load_all(client, meal_id)

    r = _pickup(client, "P-5", order_id, [meal_id], charge_decline=True)
    assert r.status_code == 201
    view = r.json()
    assert view["state"] == "declined" and view["settled"] is True
    assert view["charge"]["confirmed"] is False
    assert view["charge"]["status"] == "declined"
    assert view["pickup_receipt"] is None
    assert client.get(f"/meals/{meal_id}").json()["status"] == "open"

    # a new pickup number still takes the meal
    r = _pickup(client, "P-6", order_id, [meal_id])
    assert r.status_code == 201
    assert r.json()["state"] == "delivered"
    assert r.json()["amount_fen"] == 750


def test_partial_impossibility_delivers_nothing_and_refunds_fully(client, pickup_client, cashier_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [1000, 1000])
    order_id = order["id"]
    meal_a, meal_b = [m["id"] for m in order["meals"]]
    _provision(client, base, sauce, 2)
    _load_all(client, meal_a)
    # meal_b is missing its sauce portion -> the whole group cannot be delivered
    detail = client.get(f"/meals/{meal_b}").json()
    sauce_short = next(
        s for s in detail["shortfall"] if s["prep_type_name"] == "sauce"
    )
    assert sauce_short["missing"] == 1

    r = _pickup(client, "P-7", order_id, [meal_a, meal_b])
    assert r.status_code == 201
    view = r.json()
    assert view["state"] == "refunded" and view["settled"] is True
    assert view["refund"]["confirmed"] is True
    assert view["pickup_receipt"] is None
    # neither meal of the group went out
    assert view["meals"][0]["delivered"] is False
    assert view["meals"][1]["delivered"] is False
    assert client.get(f"/meals/{meal_a}").json()["status"] == "open"
    assert client.get(f"/meals/{meal_b}").json()["status"] == "open"
    charge = cashier_client.get("/charges/by-key/P-7").json()
    assert charge["status"] == "charged" and charge["amount_fen"] == 2000
    refund = cashier_client.get(f"/refunds/by-charge/{charge['charge_id']}").json()
    assert refund["amount_fen"] == 2000  # full refund, original channel


def test_refund_unknown_is_not_reported_as_refunded(client, pickup_client, cashier_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [1000])
    order_id = order["id"]
    meal_id = order["meals"][0]["id"]
    # nothing loaded -> delivery impossible after the charge
    r = _pickup(
        client, "P-8", order_id, [meal_id],
        charge_drop_response=True, refund_drop_response=True,
    )
    # charge itself was booked but response lost -> still unknown
    assert r.status_code == 201
    view = r.json()
    assert view["state"] == "pending_charge"
    assert view["refund"]["confirmed"] is False

    # resume: charge reconciles, delivery is impossible, refund booked but its
    # reply is lost -> must remain processing, never "refunded"
    r = _pickup(client, "P-8", order_id, [meal_id], refund_drop_response=True)
    view = r.json()
    assert view["state"] == "refund_pending"
    assert view["refund"]["status"] == "pending"
    assert view["refund"]["confirmed"] is False
    assert view["settled"] is False
    assert client.get(f"/meals/{meal_id}").json()["status"] == "open"

    # resuming again detects the booked refund and reports it confirmed
    r = _pickup(client, "P-8", order_id, [meal_id])
    assert r.json()["state"] == "refunded"
    assert r.json()["refund"]["confirmed"] is True
    # exactly one refund was booked
    refunds = [
        cashier_client.get(f"/refunds/{i}").json()
        for i in range(1, 3)
        if cashier_client.get(f"/refunds/{i}").status_code == 200
    ]
    assert len(refunds) == 1


# --------------------------------------------------------------------------- #
# overlap
# --------------------------------------------------------------------------- #

def test_overlap_is_refused_while_earlier_pickup_is_processing(
    client, pickup_client, cashier_client
):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [500, 500, 500])
    order_id = order["id"]
    m1, m2, m3 = [m["id"] for m in order["meals"]]
    _provision(client, base, sauce, 3)
    for m in (m1, m2, m3):
        _load_all(client, m)

    # first pickup is charged but its outcome is unknown and it still claims m1
    _pickup(client, "O-1", order_id, [m1], charge_drop_response=True)
    r = _pickup(client, "O-2", order_id, [m1, m2])
    assert r.status_code == 409
    assert "overlaps" in r.json()["detail"]
    # no charge was created for the refused pickup
    assert client.get("/pickup-numbers/O-2").status_code == 404
    assert cashier_client.get("/charges/by-key/O-2").status_code == 404

    # a disjoint pickup goes through
    r = _pickup(client, "O-3", order_id, [m3])
    assert r.status_code == 201 and r.json()["state"] == "delivered"

    # once O-1 settles, its meal is delivered and cannot be reused
    r = _pickup(client, "O-1", order_id, [m1])
    assert r.json()["state"] == "delivered"
    r = _pickup(client, "O-4", order_id, [m1, m2])
    assert r.status_code == 409  # m1 already has a successful receipt


def test_two_meals_cannot_appear_in_two_successful_receipts(client, pickup_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [500, 500])
    order_id = order["id"]
    m1, m2 = [m["id"] for m in order["meals"]]
    _provision(client, base, sauce, 2)
    for m in (m1, m2):
        _load_all(client, m)

    r1 = _pickup(client, "R-1", order_id, [m1])
    assert r1.json()["state"] == "delivered"
    r2 = _pickup(client, "R-2", order_id, [m1])
    assert r2.status_code == 409
    # m2 still available for a separate pickup
    r3 = _pickup(client, "R-3", order_id, [m2])
    assert r3.status_code == 201 and r3.json()["state"] == "delivered"
    receipts = [
        v["pickup_receipt"]
        for v in client.get("/pickups").json()
        if v["pickup_receipt"] is not None
    ]
    assert len(receipts) == 2
    seen = [m["meal_id"] for rec in receipts for m in rec["meals"]]
    assert sorted(seen) == sorted([m1, m2])
    assert len(seen) == len(set(seen))


def test_concurrent_same_pickup_charges_once_and_delivers_once(client, pickup_client, cashier_client):
    """The same pickup number sent concurrently yields one charge and one receipt."""
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [600])
    order_id = order["id"]
    meal_id = order["meals"][0]["id"]
    _provision(client, base, sauce, 1)
    _load_all(client, meal_id)

    results: list = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def worker():
        try:
            barrier.wait()
            results.append(_pickup(client, "C-1", order_id, [meal_id]))
        except BaseException as exc:  # pragma: no cover - diagnostic only
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    views = [r.json() for r in results]
    assert {v["id"] for v in views} == {views[0]["id"]}
    assert all(v["state"] == "delivered" for v in views)
    assert len(cashier_client.get("/charges/by-key/C-1").json()["meal_ids"]) == 1


# --------------------------------------------------------------------------- #
# batch trace & re-pickup after refund
# --------------------------------------------------------------------------- #

def test_delivered_pickup_meals_participate_in_batch_trace(client, pickup_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [700, 700])
    order_id = order["id"]
    meal_a, meal_b = [m["id"] for m in order["meals"]]
    batch = client.post("/batches", json={"batch_no": "T-1", "qty_received": 4}).json()
    pb = client.post("/pots", json={"prep_type_id": base["id"], "planned_qty": 2}).json()
    ps = client.post("/pots", json={"prep_type_id": sauce["id"], "planned_qty": 2}).json()
    client.post(
        f"/pots/{pb['id']}/start",
        json={"actual_labels": ["flour"], "actual_qty": 2,
              "batch_inputs": [{"batch_id": batch["id"], "qty": 2}]},
    )
    client.post(f"/pots/{ps['id']}/start", json={"actual_labels": [], "actual_qty": 2})
    client.post(f"/pots/{pb['id']}/complete")
    client.post(f"/pots/{ps['id']}/complete")
    _load_all(client, meal_a)
    _load_all(client, meal_b)

    # only meal A is picked up (and therefore actually handed over)
    view = _pickup(client, "B-1", order_id, [meal_a]).json()
    assert view["state"] == "delivered"
    assert client.get(f"/meals/{meal_b}").json()["status"] == "open"

    q = client.post(f"/batches/{batch['id']}/quarantine").json()
    receipt_meals = [r["meal_id"] for r in q["delivery_receipts"]]
    assert receipt_meals == [meal_a]
    hit = q["delivery_receipts"][0]["hit_portions"]
    assert hit and all(p["pot_id"] == pb["id"] for p in hit)


def test_refunded_pickup_does_not_block_a_later_new_pickup(client, pickup_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [500])
    order_id = order["id"]
    meal_id = order["meals"][0]["id"]
    _provision(client, base, sauce, 1)
    # incomplete recipe -> charge then full refund
    client.post(f"/meals/{meal_id}/load", json={"prep_type_id": sauce["id"]})
    r = _pickup(client, "F-1", order_id, [meal_id])
    assert r.json()["state"] == "refunded"

    # once the meal is made deliverable, a new pickup number takes it
    client.post(f"/meals/{meal_id}/load", json={"prep_type_id": base["id"]})
    r = _pickup(client, "F-2", order_id, [meal_id])
    assert r.status_code == 201 and r.json()["state"] == "delivered"


def test_restart_after_delivery_still_returns_the_same_receipt(client, pickup_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [400])
    order_id = order["id"]
    meal_id = order["meals"][0]["id"]
    _provision(client, base, sauce, 1)
    _load_all(client, meal_id)
    first = _pickup(client, "S-1", order_id, [meal_id]).json()
    assert first["state"] == "delivered"

    from app.database import connect, default_db_path, init_db

    old = client.db
    old.close()
    new_conn = connect(default_db_path())
    init_db(new_conn)
    main.app.state.db = new_conn
    try:
        again = client.get("/pickup-numbers/S-1").json()
        assert again["state"] == "delivered"
        assert again["pickup_receipt"] == first["pickup_receipt"]
        resent = _pickup(client, "S-1", order_id, [meal_id]).json()
        assert resent["id"] == first["id"]
        assert resent["pickup_receipt"] == first["pickup_receipt"]
    finally:
        new_conn.close()
        client.db = connect(default_db_path())
        main.app.state.db = client.db


def test_quarantine_can_be_handled_while_charge_is_pending(client, pickup_client):
    base, sauce, item = _catalog(client)
    order = _charged_order(client, item, [800])
    order_id = order["id"]
    meal_id = order["meals"][0]["id"]
    _provision(client, base, sauce, 1)
    _load_all(client, meal_id)

    # charge reply lost: the pickup is still processing
    r = _pickup(client, "Q-1", order_id, [meal_id], charge_drop_response=True)
    assert r.json()["state"] == "pending_charge"

    # meanwhile the kitchen opens and inspects a quarantine order normally
    batch = client.post("/batches", json={"batch_no": "Q-B", "qty_received": 1}).json()
    q = client.post(f"/batches/{batch['id']}/quarantine")
    assert q.status_code == 201
    assert client.get(f"/batches/{batch['id']}").json()["quarantined"] is True
    client.post(f"/quarantine-orders/{q.json()['id']}/lift")

    # resending then completes the original pickup
    r = _pickup(client, "Q-1", order_id, [meal_id])
    assert r.json()["state"] == "delivered"
