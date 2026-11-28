"""Charged pickup settlement (模拟收费取餐).

Cross-process rules implemented here:

* The kitchen and the cashier never share a transaction. Every local intent /
  state transition is committed *before* the external call, and the outcome is
  recorded from a fresh commit afterwards. Repeating any step is safe.
* Idempotency is by pickup number: the same pickup number with the same set of
  meal numbers resumes / returns that settlement; the same pickup number with a
  different set is rejected. Meal-number order is irrelevant.
* The database lock is never held across an HTTP call, so normal kitchen work
  (exclusion changes, quarantine handling, preparation) continues while a
  charge or refund outcome is unknown.
* The charge covers exactly the submitted meal numbers; receipt and delivery
  cover exactly those meals and nothing else.
* After a confirmed charge, if every selected meal is still undelivered and
  satisfies the original delivery conditions, the whole group is delivered in
  one local transaction and a mock pickup receipt lists the pickup number, the
  amount and each meal's delivery receipt number.
* If the whole group cannot be delivered, no meal of that settlement is
  delivered and the full charge must be refunded. Until the refund is
  *confirmed*, the settlement is still reported as processing, never refunded.
* Overlapping pickup numbers are refused while an earlier settlement is still
  claiming the meals, so a meal ends up in at most one successful receipt and
  no losing settlement keeps a charge. When an overlap does occur (both were
  charged before either settled), the first to deliver wins and the other is
  fully refunded with no partial delivery.
"""
from __future__ import annotations

import sqlite3
import threading
from typing import Any

from . import services
from .cashier_client import CashierClient, CashierRejected, CashierUnavailable
from .database import savepoint
from .locks import db_lock

FINAL_STATES = {"delivered", "refunded", "declined"}
# Settlements that still hold a claim on their meals. A new pickup number may
# not overlap them; once they are delivered/refunded/declined they release
# undelivered meals for a fresh pickup number.
CLAIMING_STATES = ("intent", "pending_charge", "held", "refund_pending")
CHARGE_CONFIRMED_STATES = {"held", "delivered", "refund_pending", "refunded"}

# One in-process driver per settlement at a time. Resending the same pickup
# number concurrently must wait for the in-flight attempt, not start a second
# charge / delivery / refund sequence on the same settlement.
_driver_locks: dict[int, tuple[str, threading.Lock]] = {}
_driver_guard = threading.Lock()


def _driver_lock(settlement_id: int, pickup_no: str) -> threading.Lock:
    with _driver_guard:
        entry = _driver_locks.get(settlement_id)
        if entry is None or entry[0] != pickup_no:
            entry = (pickup_no, threading.Lock())
            _driver_locks[settlement_id] = entry
        return entry[1]


def _now_sql() -> str:
    return "strftime('%Y-%m-%dT%H:%M:%fZ','now')"


# --------------------------------------------------------------------------- #
# rows / views
# --------------------------------------------------------------------------- #

def get_settlement_row(conn: sqlite3.Connection, settlement_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM pickup_settlements WHERE id = ?", (settlement_id,)
    ).fetchone()
    if row is None:
        raise services.DomainError(404, f"pickup settlement {settlement_id} not found")
    return row


def find_by_pickup_no(conn: sqlite3.Connection, pickup_no: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM pickup_settlements WHERE pickup_no = ?", (pickup_no,)
    ).fetchone()


def _settlement_meals(conn: sqlite3.Connection, settlement_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM pickup_settlement_meals WHERE settlement_id = ? "
        "ORDER BY meal_id",
        (settlement_id,),
    ).fetchall()


def _meal_ids(conn: sqlite3.Connection, settlement_id: int) -> set[int]:
    return {r["meal_id"] for r in _settlement_meals(conn, settlement_id)}


def _receipt(conn: sqlite3.Connection, settlement_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM pickup_receipts WHERE settlement_id = ?", (settlement_id,)
    ).fetchone()


def settlement_view(conn: sqlite3.Connection, settlement_id: int) -> dict[str, Any]:
    """Public view. Facts are only reported once confirmed."""
    row = get_settlement_row(conn, settlement_id)
    meal_rows = _settlement_meals(conn, settlement_id)
    receipt_row = _receipt(conn, settlement_id)
    state = row["state"]

    receipt = None
    if receipt_row:
        receipt_meal_rows = conn.execute(
            "SELECT * FROM pickup_receipt_meals WHERE receipt_id = ? ORDER BY meal_id",
            (receipt_row["id"],),
        ).fetchall()
        price_by_meal = {m["meal_id"]: m["registered_price_fen"] for m in meal_rows}
        receipt = {
            "mock_pickup_receipt": f"MOCK-PICK-{receipt_row['id']:06d}",
            "pickup_no": receipt_row["pickup_no"],
            "order_id": receipt_row["order_id"],
            "amount_fen": receipt_row["amount_fen"],
            "meals": [
                {
                    "meal_id": r["meal_id"],
                    "registered_price_fen": price_by_meal[r["meal_id"]],
                    "mock_delivery_receipt": r["delivery_receipt"],
                }
                for r in receipt_meal_rows
            ],
        }

    if state in CHARGE_CONFIRMED_STATES:
        charge_status = "charged"
    elif state == "declined":
        charge_status = "declined"
    elif state == "pending_charge":
        charge_status = "unknown"
    else:
        charge_status = "none"

    return {
        "id": row["id"],
        "seq": row["seq"],
        "pickup_no": row["pickup_no"],
        "order_id": row["order_id"],
        "state": state,
        # settled = outcome confirmed and no further work is needed.
        "settled": state in FINAL_STATES,
        # processing = unknown outcome or outstanding work. Never "refunded"
        # before the cashier confirms it.
        "processing": state not in FINAL_STATES,
        "charge": {
            "confirmed": state in CHARGE_CONFIRMED_STATES,
            # charged | declined | unknown | none
            "status": charge_status,
            "reference": row["charge_ref"],
        },
        "refund": {
            "confirmed": state == "refunded",
            "required": state in {"refund_pending", "refunded"},
            # refunded | pending | none
            "status": (
                "refunded" if state == "refunded"
                else "pending" if state == "refund_pending"
                else "none"
            ),
            "reference": row["refund_ref"],
        },
        "amount_fen": row["amount_fen"],
        "failure_reason": row["failure_reason"],
        "meals": [
            {
                "meal_id": m["meal_id"],
                "registered_price_fen": m["registered_price_fen"],
                "delivered": bool(m["delivered"]),
                "mock_delivery_receipt": m["delivery_receipt"],
            }
            for m in meal_rows
        ],
        "pickup_receipt": receipt,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def get_settlement(conn: sqlite3.Connection, settlement_id: int) -> dict[str, Any]:
    return settlement_view(conn, settlement_id)


def find_view_by_pickup_no(
    conn: sqlite3.Connection, pickup_no: str
) -> dict[str, Any]:
    row = find_by_pickup_no(conn, pickup_no)
    if row is None:
        raise services.DomainError(404, f"pickup number '{pickup_no}' not found")
    return settlement_view(conn, row["id"])


def list_settlements(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        settlement_view(conn, r["id"])
        for r in conn.execute("SELECT id FROM pickup_settlements ORDER BY seq").fetchall()
    ]


# --------------------------------------------------------------------------- #
# intent acceptance (local, one committed transaction)
# --------------------------------------------------------------------------- #

def _normalise_pickup_no(pickup_no: str) -> str:
    if not isinstance(pickup_no, str) or not pickup_no.strip():
        raise services.DomainError(422, "pickup number is required")
    return pickup_no.strip()


def _validate_meals(
    conn: sqlite3.Connection, order_id: int, meal_ids: list[int]
) -> set[int]:
    ids = set(meal_ids)
    if not ids:
        raise services.DomainError(422, "a pickup needs a non-empty set of meal numbers")
    if len(ids) != len(meal_ids):
        raise services.DomainError(422, "meal numbers must not be repeated")
    for meal_id in ids:
        if not isinstance(meal_id, int) or isinstance(meal_id, bool) or meal_id <= 0:
            raise services.DomainError(422, "meal numbers must be positive integers")
        meal = conn.execute(
            "SELECT id, order_id, status FROM meals WHERE id = ?", (meal_id,)
        ).fetchone()
        if meal is None:
            raise services.DomainError(404, f"meal {meal_id} not found")
        if meal["order_id"] != order_id:
            raise services.DomainError(
                409,
                f"meal {meal_id} does not belong to order {order_id}; one pickup "
                f"settlement must stay inside a single charged order",
            )
        if conn.execute(
            "SELECT 1 FROM meal_prices WHERE meal_id = ?", (meal_id,)
        ).fetchone() is None:
            raise services.DomainError(409, f"meal {meal_id} has no registered price")
        if meal["status"] != "open":
            raise services.DomainError(
                409, f"meal {meal_id} is already delivered and cannot be picked up again"
            )
    return ids


def _accept_intent(
    conn: sqlite3.Connection,
    *,
    pickup_no: str,
    order_id: int,
    meal_ids: list[int],
) -> tuple[sqlite3.Row, bool]:
    """Resolve the submission to a settlement, creating a durable intent if new.

    Same pickup number + same meal set -> resume it.
    Same pickup number + different set -> 409 (no modification of an issued
    pickup number).
    """
    pickup_no = _normalise_pickup_no(pickup_no)
    existing = find_by_pickup_no(conn, pickup_no)
    if not isinstance(order_id, int) or isinstance(order_id, bool) or order_id <= 0:
        raise services.DomainError(422, "order id must be a positive integer")
    ids = set(meal_ids)
    if not ids:
        raise services.DomainError(422, "a pickup needs a non-empty set of meal numbers")

    if existing is not None:
        if existing["order_id"] != order_id:
            raise services.DomainError(
                409,
                f"pickup number '{pickup_no}' already belongs to order "
                f"{existing['order_id']}",
            )
        if _meal_ids(conn, existing["id"]) != ids:
            raise services.DomainError(
                409,
                f"pickup number '{pickup_no}' was already submitted with a "
                f"different set of meal numbers",
            )
        return existing, False

    order = conn.execute(
        "SELECT id FROM customer_orders WHERE id = ?", (order_id,)
    ).fetchone()
    if order is None:
        raise services.DomainError(404, f"order {order_id} not found")
    billing = conn.execute(
        "SELECT charge_mode FROM order_billing WHERE order_id = ?", (order_id,)
    ).fetchone()
    if billing is None:
        raise services.DomainError(
            409,
            f"order {order_id} keeps the original interface and is not charged; "
            f"it has no pickup settlement",
        )
    ids = _validate_meals(conn, order_id, meal_ids)

    # Refuse overlap with a settlement that still claims these meals. Refusing
    # is the chosen resolution for overlap; a meal can then never sit in two
    # charged settlements at once.
    for other in conn.execute(
        "SELECT * FROM pickup_settlements WHERE state IN (%s) ORDER BY seq"
        % ",".join("?" for _ in CLAIMING_STATES),
        CLAIMING_STATES,
    ).fetchall():
        clash = _meal_ids(conn, other["id"]) & ids
        if clash:
            raise services.DomainError(
                409,
                f"pickup number '{pickup_no}' overlaps pickup "
                f"'{other['pickup_no']}' (state={other['state']}) which still "
                f"claims meal(s) {sorted(clash)}; wait for it to settle or use "
                f"other meals",
            )

    price_rows = conn.execute(
        "SELECT meal_id, price_fen FROM meal_prices WHERE meal_id IN (%s)"
        % ",".join("?" for _ in ids),
        tuple(sorted(ids)),
    ).fetchall()
    prices = {r["meal_id"]: r["price_fen"] for r in price_rows}
    amount = sum(prices.values())
    if amount <= 0:  # defensive; prices are positive by schema
        raise services.DomainError(422, "pickup amount must be positive")

    seq = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS s FROM pickup_settlements"
    ).fetchone()["s"]
    cur = conn.execute(
        "INSERT INTO pickup_settlements "
        "(seq, pickup_no, order_id, state, amount_fen) "
        "VALUES (?, ?, ?, 'intent', ?)",
        (seq, pickup_no, order_id, amount),
    )
    settlement_id = cur.lastrowid
    for meal_id in sorted(ids):
        conn.execute(
            "INSERT INTO pickup_settlement_meals "
            "(settlement_id, meal_id, registered_price_fen) VALUES (?, ?, ?)",
            (settlement_id, meal_id, prices[meal_id]),
        )
    return get_settlement_row(conn, settlement_id), True


# --------------------------------------------------------------------------- #
# local group delivery / refund commit
# --------------------------------------------------------------------------- #

def _deliver_group(conn: sqlite3.Connection, settlement_id: int) -> None:
    """Deliver exactly the selected meals and write the mock pickup receipt.

    Runs inside a savepoint: any failure rolls the whole group back, so a
    settlement never hands out a partial group.
    """
    row = get_settlement_row(conn, settlement_id)
    problems: list[str] = []
    for m in _settlement_meals(conn, settlement_id):
        meal = conn.execute(
            "SELECT id, order_id, status FROM meals WHERE id = ?", (m["meal_id"],)
        ).fetchone()
        if meal is None:
            problems.append(f"meal {m['meal_id']} not found")
            continue
        if meal["order_id"] != row["order_id"]:
            problems.append(f"meal {m['meal_id']} does not belong to this order")
            continue
        if meal["status"] != "open":
            problems.append(f"meal {m['meal_id']} is already delivered elsewhere")
            continue
        blockers = services.check_meal_deliverable(conn, m["meal_id"])
        if blockers:
            problems.append(f"meal {m['meal_id']}: " + "; ".join(blockers))
    if problems:
        raise services.DomainError(
            409, "pickup group cannot be delivered: " + " | ".join(problems)
        )
    if _receipt(conn, settlement_id) is not None:  # pragma: no cover - defensive
        raise services.DomainError(409, "pickup receipt already exists")

    delivery_receipts: dict[int, str] = {}
    for m in _settlement_meals(conn, settlement_id):
        meal = conn.execute(
            "SELECT * FROM meals WHERE id = ?", (m["meal_id"],)
        ).fetchone()
        detail = services._deliver_meal_core(conn, meal)
        delivery_receipts[m["meal_id"]] = detail["mock_delivery_receipt"]
        conn.execute(
            "UPDATE pickup_settlement_meals SET delivered = 1, delivery_receipt = ? "
            "WHERE settlement_id = ? AND meal_id = ?",
            (delivery_receipts[m["meal_id"]], settlement_id, m["meal_id"]),
        )

    cur = conn.execute(
        "INSERT INTO pickup_receipts "
        "(settlement_id, pickup_no, order_id, amount_fen) VALUES (?, ?, ?, ?)",
        (settlement_id, row["pickup_no"], row["order_id"], row["amount_fen"]),
    )
    receipt_id = cur.lastrowid
    for meal_id in sorted(delivery_receipts):
        conn.execute(
            "INSERT INTO pickup_receipt_meals (receipt_id, meal_id, delivery_receipt) "
            "VALUES (?, ?, ?)",
            (receipt_id, meal_id, delivery_receipts[meal_id]),
        )
    conn.execute(
        f"UPDATE pickup_settlements SET state = 'delivered', failure_reason = NULL, "
        f"updated_at = {_now_sql()} WHERE id = ?",
        (settlement_id,),
    )


def _commit_refund_required(
    conn: sqlite3.Connection, settlement_id: int, reason: str
) -> str:
    conn.execute(
        f"UPDATE pickup_settlements SET state = 'refund_pending', failure_reason = ?, "
        f"updated_at = {_now_sql()} WHERE id = ?",
        (reason, settlement_id),
    )
    return "refund_pending"


def _settle_after_charge(conn: sqlite3.Connection, settlement_id: int) -> str:
    """Charge is confirmed. Deliver the whole group or commit to a full refund."""
    if _receipt(conn, settlement_id) is not None:
        # Already delivered by an earlier attempt of this same settlement.
        return "delivered"
    taken: list[int] = []
    for m in _settlement_meals(conn, settlement_id):
        if m["delivered"]:
            continue
        meal = conn.execute(
            "SELECT status FROM meals WHERE id = ?", (m["meal_id"],)
        ).fetchone()
        if meal is not None and meal["status"] == "delivered":
            taken.append(m["meal_id"])
    if taken:
        return _commit_refund_required(
            conn,
            settlement_id,
            f"meal(s) {taken} already belong to another successful receipt; this "
            f"group cannot be delivered in full and must be refunded",
        )

    try:
        with savepoint(conn):
            _deliver_group(conn, settlement_id)
    except services.DomainError as exc:
        # Savepoint rolled back every delivery; nothing went out.
        return _commit_refund_required(
            conn, settlement_id, exc.detail + "; full refund required"
        )
    return "delivered"


# --------------------------------------------------------------------------- #
# external cashier calls (database lock released for the HTTP request)
# --------------------------------------------------------------------------- #

CHARGE_SIM_KEYS = (
    "charge_decline",
    "charge_drop_response",
    "charge_delay_seconds",
    "decline_reason",
)
REFUND_SIM_KEYS = ("refund_drop_response", "refund_delay_seconds")


def _charge(
    conn: sqlite3.Connection,
    client: CashierClient,
    settlement_id: int,
    simulate: dict[str, Any],
) -> str:
    with db_lock:
        row = get_settlement_row(conn, settlement_id)
        meals = _settlement_meals(conn, settlement_id)
        payload = {
            "pickup_no": row["pickup_no"],
            "order_id": row["order_id"],
            "meal_ids": sorted(m["meal_id"] for m in meals),
            "amount_fen": row["amount_fen"],
            "idempotency_key": row["pickup_no"],
        }
    # No lock here: the kitchen keeps serving while the cashier thinks.
    try:
        result = client.charge(
            **payload,
            simulate={k: simulate[k] for k in CHARGE_SIM_KEYS if k in simulate},
        )
    except CashierRejected as exc:
        # A 4xx is a definite answer, but a *replayed* charge request can also
        # return 409 (e.g. the original reply was lost and details differ).
        # Only trust it as a decline when the cashier confirms there is no
        # booked charge; otherwise treat the outcome as unknown.
        try:
            existing = client.get_charge_by_key(payload["idempotency_key"])
        except (CashierUnavailable, CashierRejected):
            raise CashierUnavailable(f"charge outcome unconfirmed: {exc.detail}") from exc
        if existing.get("status") == "charged":
            result = existing
        elif existing.get("status") == "declined":
            result = existing
        else:
            raise services.DomainError(409, f"cashier refused: {exc.detail}")
    with db_lock:
        if result.get("status") == "declined":
            conn.execute(
                f"UPDATE pickup_settlements SET state = 'declined', charge_ref = ?, "
                f"failure_reason = ?, updated_at = {_now_sql()} WHERE id = ?",
                (
                    result.get("charge_id"),
                    result.get("decline_reason") or "cashier declined the charge",
                    settlement_id,
                ),
            )
        else:
            conn.execute(
                f"UPDATE pickup_settlements SET state = 'held', charge_ref = ?, "
                f"updated_at = {_now_sql()} WHERE id = ?",
                (str(result["charge_id"]), settlement_id),
            )
        conn.commit()
    return get_settlement_row(conn, settlement_id)["state"]


def _refund(
    conn: sqlite3.Connection,
    client: CashierClient,
    settlement_id: int,
    simulate: dict[str, Any],
) -> str:
    with db_lock:
        row = get_settlement_row(conn, settlement_id)
        charge_ref = row["charge_ref"]
        pickup_no = row["pickup_no"]
    # Never keep the lock across this call.
    try:
        result = client.refund(
            charge_id=charge_ref,
            idempotency_key=f"refund:{pickup_no}",
            simulate={k: simulate[k] for k in REFUND_SIM_KEYS if k in simulate},
        )
    except CashierRejected as exc:
        # A repeated refund may answer 409 if the key was reused; verify that a
        # refund really exists before claiming it happened.
        try:
            existing = client.get_refund_by_charge(charge_ref)
        except (CashierUnavailable, CashierRejected):
            raise CashierUnavailable(f"refund outcome unconfirmed: {exc.detail}") from exc
        result = existing
    with db_lock:
        conn.execute(
            f"UPDATE pickup_settlements SET state = 'refunded', refund_ref = ?, "
            f"failure_reason = NULL, updated_at = {_now_sql()} WHERE id = ?",
            (str(result.get("refund_id")), settlement_id),
        )
        conn.commit()
    return "refunded"


# --------------------------------------------------------------------------- #
# driver
# --------------------------------------------------------------------------- #

def submit(
    conn: sqlite3.Connection,
    client: CashierClient,
    *,
    pickup_no: str,
    order_id: int,
    meal_ids: list[int],
    simulate: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Accept / resume a pickup and drive it as far as *confirmed* facts allow.

    Returns ``(view, created)``. The view can be final (delivered / declined /
    refunded) or still ``processing`` (unknown charge or refund outcome).
    Unknown outcomes are never reported as success or as refunded; repeating
    the same pickup number later resumes exactly this settlement.
    """
    simulate = simulate or {}

    with db_lock:
        try:
            row, created = _accept_intent(
                conn, pickup_no=pickup_no, order_id=order_id, meal_ids=meal_ids
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    settlement_id = row["id"]

    with _driver_lock(settlement_id, row["pickup_no"]):
        for _ in range(10):
            with db_lock:
                state = get_settlement_row(conn, settlement_id)["state"]
            if state in FINAL_STATES:
                break

            if state == "intent":
                with db_lock:
                    conn.execute(
                        f"UPDATE pickup_settlements SET state = 'pending_charge', "
                        f"updated_at = {_now_sql()} WHERE id = ?",
                        (settlement_id,),
                    )
                    conn.commit()
                state = "pending_charge"

            if state == "pending_charge":
                try:
                    _charge(conn, client, settlement_id, simulate)
                except CashierUnavailable:
                    # Booked or not, it is unknown. The intent is durable; the
                    # same pickup number will resume it.
                    break
                except CashierRejected as exc:
                    with db_lock:
                        conn.execute(
                            f"UPDATE pickup_settlements SET state = 'declined', "
                            f"failure_reason = ?, updated_at = {_now_sql()} WHERE id = ?",
                            (f"cashier refused: {exc.detail}", settlement_id),
                        )
                        conn.commit()
                    break
                continue

            if state == "held":
                with db_lock:
                    try:
                        _settle_after_charge(conn, settlement_id)
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
                continue

            if state == "refund_pending":
                try:
                    _refund(conn, client, settlement_id, simulate)
                except CashierUnavailable:
                    break
                except CashierRejected as exc:
                    # Refund still unconfirmed: keep refund_pending, stay processing.
                    with db_lock:
                        conn.execute(
                            f"UPDATE pickup_settlements SET failure_reason = ?, "
                            f"updated_at = {_now_sql()} WHERE id = ?",
                            (f"refund not confirmed: {exc.detail}", settlement_id),
                        )
                        conn.commit()
                    break
                except Exception as exc:  # pragma: no cover - defensive
                    # Unknown result of our own call: stay processing, record why.
                    with db_lock:
                        conn.execute(
                            f"UPDATE pickup_settlements SET failure_reason = ?, "
                            f"updated_at = {_now_sql()} WHERE id = ?",
                            (f"refund attempt failed ({exc}); outcome unknown", settlement_id),
                        )
                        conn.commit()
                    break
                continue

            break  # unexpected state: report as-is

        with db_lock:
            return settlement_view(conn, settlement_id), created
