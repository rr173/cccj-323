"""Domain services for the open kitchen.

Rule summary implemented here (see README for the full mapping):

* A menu item is a fixed recipe of preparation-type portions; prep types carry
  fixed ingredient labels. Customers may add exclusion labels per meal.
* Pots batch portions of one prep type. A planned pot only holds *demands*
  (reservations). At start the pot locks actual labels (fixed labels required)
  and the actual quantity; both are immutable afterwards ("不可追溯更改").
* A finished pot hands portions out individually. A portion is either in the
  common container (free or reserved for one meal), loaded into one meal, or
  discarded. A portion can be held by at most one meal at a time.
* Before delivery every portion must come from a completed pot whose labels
  contain none of the meal's current exclusions, and the full recipe quantity
  must be loaded. Meal prep is not delivery.
* Exclusions may change until delivery. Reservations on not-started pots can
  be withdrawn. Started pots run to completion; their non-compliant
  reservations are released to other compatible meals. A non-compliant portion
  already loaded into the meal can only be discarded, never returned.
* All contention is resolved strictly by acceptance order (row id order).
"""
from __future__ import annotations

import sqlite3
from typing import Any

from .database import dumps_labels, loads_labels


class DomainError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def _get(conn: sqlite3.Connection, table: str, obj_id: int) -> sqlite3.Row:
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (obj_id,)).fetchone()
    if row is None:
        raise DomainError(404, f"{table[:-1]} {obj_id} not found")
    return row


def _prep_type(conn: sqlite3.Connection, prep_type_id: int) -> sqlite3.Row:
    return _get(conn, "prep_types", prep_type_id)


def _fixed_labels(conn: sqlite3.Connection, prep_type_id: int) -> list[str]:
    return loads_labels(_prep_type(conn, prep_type_id)["fixed_labels"])


def _pot_labels(conn: sqlite3.Connection, pot: sqlite3.Row) -> list[str]:
    """Labels known for a pot: fixed labels before start, actual labels after."""
    if pot["status"] == "planned":
        return _fixed_labels(conn, pot["prep_type_id"])
    return loads_labels(pot["actual_labels"])


def _compatible(labels: list[str], exclusions: list[str]) -> bool:
    return set(labels).isdisjoint(set(exclusions))


def _recipe_demand(conn: sqlite3.Connection, meal_id: int) -> dict[int, int]:
    rows = conn.execute(
        """
        SELECT rl.prep_type_id AS pt, rl.qty AS qty
        FROM meals m
        JOIN recipe_lines rl ON rl.menu_item_id = m.menu_item_id
        WHERE m.id = ?
        """,
        (meal_id,),
    ).fetchall()
    return {r["pt"]: r["qty"] for r in rows}


def _held_alloc(conn: sqlite3.Connection, meal_id: int) -> dict[int, int]:
    """Held for *allocation* purposes: real portions (reserved or loaded)
    plus claims on planned pots. Discarded portions count for nothing."""
    counts: dict[int, int] = {}
    for r in conn.execute(
        """
        SELECT po.prep_type_id AS pt, COUNT(*) AS c
        FROM portions p JOIN pots po ON po.id = p.pot_id
        WHERE p.meal_id = ? AND p.state != 'discarded'
        GROUP BY po.prep_type_id
        """,
        (meal_id,),
    ).fetchall():
        counts[r["pt"]] = r["c"]
    for r in conn.execute(
        "SELECT prep_type_id AS pt, qty FROM reservations WHERE meal_id = ?",
        (meal_id,),
    ).fetchall():
        counts[r["pt"]] = counts.get(r["pt"], 0) + r["qty"]
    return counts


def _loaded_counts(conn: sqlite3.Connection, meal_id: int) -> dict[int, int]:
    """Only portions physically loaded into the meal (delivery requirement)."""
    return {
        r["prep_type_id"]: r["c"]
        for r in conn.execute(
            """
            SELECT po.prep_type_id, COUNT(*) AS c
            FROM portions p JOIN pots po ON po.id = p.pot_id
            WHERE p.meal_id = ? AND p.state = 'loaded'
            GROUP BY po.prep_type_id
            """,
            (meal_id,),
        ).fetchall()
    }


def _unmet_alloc(conn: sqlite3.Connection, meal_id: int) -> dict[int, int]:
    """What the engine still needs to allocate (reservation or real portion)."""
    demand = _recipe_demand(conn, meal_id)
    held = _held_alloc(conn, meal_id)
    return {pt: max(0, qty - held.get(pt, 0)) for pt, qty in demand.items()}


def _unmet_loaded(conn: sqlite3.Connection, meal_id: int) -> dict[int, int]:
    """What the kitchen still has to physically load before delivery."""
    demand = _recipe_demand(conn, meal_id)
    loaded = _loaded_counts(conn, meal_id)
    return {pt: max(0, qty - loaded.get(pt, 0)) for pt, qty in demand.items()}


def _is_withdrawn(conn: sqlite3.Connection, meal_id: int, prep_type_id: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM withdrawn_claims WHERE meal_id = ? AND prep_type_id = ?",
        (meal_id, prep_type_id),
    ).fetchone() is not None


# --------------------------------------------------------------------------- #
# allocation engine
# --------------------------------------------------------------------------- #

def _prune(conn: sqlite3.Connection) -> None:
    """Release claims that are no longer valid after a state change."""
    for rv in conn.execute("SELECT * FROM reservations").fetchall():
        meal = conn.execute(
            "SELECT status, exclusions FROM meals WHERE id = ?", (rv["meal_id"],)
        ).fetchone()
        if meal is None or meal["status"] != "open":
            conn.execute("DELETE FROM reservations WHERE id = ?", (rv["id"],))
            continue
        demand = _recipe_demand(conn, rv["meal_id"]).get(rv["prep_type_id"], 0)
        held_real = _held_real_count(conn, rv["meal_id"], rv["prep_type_id"])
        need = max(0, demand - held_real)
        if need <= 0 or _is_withdrawn(conn, rv["meal_id"], rv["prep_type_id"]):
            conn.execute("DELETE FROM reservations WHERE id = ?", (rv["id"],))
            continue
        # A planned pot can never shed its prep type's fixed labels.
        if not _compatible(
            _fixed_labels(conn, rv["prep_type_id"]),
            loads_labels(meal["exclusions"]),
        ):
            conn.execute("DELETE FROM reservations WHERE id = ?", (rv["id"],))
            continue
        if rv["qty"] > need:
            conn.execute("UPDATE reservations SET qty = ? WHERE id = ?", (need, rv["id"]))

    # Reservations attached to real portions (active/done pots).
    rows = conn.execute(
        """
        SELECT p.id AS portion_id, p.meal_id AS meal_id, po.id AS pot_id
        FROM portions p JOIN pots po ON po.id = p.pot_id
        WHERE p.state = 'container' AND p.meal_id IS NOT NULL
        """
    ).fetchall()
    for r in rows:
        meal = conn.execute(
            "SELECT status, exclusions FROM meals WHERE id = ?", (r["meal_id"],)
        ).fetchone()
        pot = conn.execute("SELECT * FROM pots WHERE id = ?", (r["pot_id"],)).fetchone()
        release = (
            meal is None
            or meal["status"] != "open"
            or not _compatible(_pot_labels(conn, pot), loads_labels(meal["exclusions"]))
        )
        if not release:
            demand = _recipe_demand(conn, r["meal_id"]).get(pot["prep_type_id"], 0)
            release = _held_real_count(conn, r["meal_id"], pot["prep_type_id"]) > demand
        if release:
            conn.execute(
                "UPDATE portions SET meal_id = NULL WHERE id = ?", (r["portion_id"],)
            )


def _held_real_count(conn: sqlite3.Connection, meal_id: int, prep_type_id: int) -> int:
    row = conn.execute(
        """
        SELECT COUNT(*) AS c
        FROM portions p JOIN pots po ON po.id = p.pot_id
        WHERE p.meal_id = ? AND po.prep_type_id = ? AND p.state != 'discarded'
        """,
        (meal_id, prep_type_id),
    ).fetchone()
    return row["c"]


def _earliest_candidate(
    conn: sqlite3.Connection,
    prep_type_id: int,
    labels: list[str],
    *,
    respect_withdrawn: bool = False,
) -> sqlite3.Row | None:
    """Earliest open meal (acceptance order) that still needs this prep type
    and whose exclusions are compatible with the given labels."""
    meals = conn.execute(
        """
        SELECT m.* FROM meals m
        JOIN recipe_lines rl ON rl.menu_item_id = m.menu_item_id
        WHERE m.status = 'open' AND rl.prep_type_id = ?
        ORDER BY m.id
        """,
        (prep_type_id,),
    ).fetchall()
    for meal in meals:
        if not _compatible(labels, loads_labels(meal["exclusions"])):
            continue
        if respect_withdrawn and _is_withdrawn(conn, meal["id"], prep_type_id):
            continue
        demand = _recipe_demand(conn, meal["id"]).get(prep_type_id, 0)
        if _held_alloc(conn, meal["id"]).get(prep_type_id, 0) < demand:
            return meal
    return None


def reallocate(conn: sqlite3.Connection) -> None:
    """Match every free portion / pot capacity to waiting meals.

    Priority: real portions of completed pots first (they can be loaded now),
    then portions of active pots, then free capacity of planned pots, oldest
    first. Within each source, meals win strictly by acceptance order.
    """
    _prune(conn)

    free_portions = conn.execute(
        """
        SELECT p.*, po.status AS pot_status, po.prep_type_id AS pt
        FROM portions p JOIN pots po ON po.id = p.pot_id
        WHERE p.state = 'container' AND p.meal_id IS NULL
        ORDER BY CASE po.status WHEN 'done' THEN 0 WHEN 'active' THEN 1 ELSE 2 END,
                 po.id, p.seq
        """
    ).fetchall()
    for portion in free_portions:
        pot = conn.execute("SELECT * FROM pots WHERE id = ?", (portion["pot_id"],)).fetchone()
        meal = _earliest_candidate(
            conn, portion["pt"], _pot_labels(conn, pot)
        )
        if meal is not None:
            conn.execute(
                "UPDATE portions SET meal_id = ? WHERE id = ?",
                (meal["id"], portion["id"]),
            )

    planned_pots = conn.execute(
        "SELECT * FROM pots WHERE status = 'planned' ORDER BY id"
    ).fetchall()
    for pot in planned_pots:
        while True:
            reserved = conn.execute(
                "SELECT COALESCE(SUM(qty),0) AS c FROM reservations WHERE pot_id = ?",
                (pot["id"],),
            ).fetchone()["c"]
            free_cap = pot["planned_qty"] - reserved
            if free_cap <= 0:
                break
            meal = _earliest_candidate(
                conn,
                pot["prep_type_id"],
                _fixed_labels(conn, pot["prep_type_id"]),
                respect_withdrawn=True,
            )
            if meal is None:
                break
            demand = _recipe_demand(conn, meal["id"])[pot["prep_type_id"]]
            need = demand - _held_alloc(conn, meal["id"]).get(pot["prep_type_id"], 0)
            take = min(free_cap, need)
            existing = conn.execute(
                "SELECT id, qty FROM reservations WHERE meal_id = ? AND pot_id = ?",
                (meal["id"], pot["id"]),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE reservations SET qty = ? WHERE id = ?",
                    (existing["qty"] + take, existing["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO reservations (meal_id, pot_id, prep_type_id, qty) "
                    "VALUES (?, ?, ?, ?)",
                    (meal["id"], pot["id"], pot["prep_type_id"], take),
                )


# --------------------------------------------------------------------------- #
# catalog / setup
# --------------------------------------------------------------------------- #

def create_prep_type(conn: sqlite3.Connection, name: str, fixed_labels: list[str]) -> dict:
    try:
        cur = conn.execute(
            "INSERT INTO prep_types (name, fixed_labels) VALUES (?, ?)",
            (name, dumps_labels(fixed_labels)),
        )
    except sqlite3.IntegrityError:
        raise DomainError(409, f"prep type '{name}' already exists")
    row = _prep_type(conn, cur.lastrowid)
    return {"id": row["id"], "name": row["name"], "fixed_labels": loads_labels(row["fixed_labels"])}


def create_menu_item(
    conn: sqlite3.Connection,
    name: str,
    description: str,
    recipe: list[dict[str, Any]],
) -> dict:
    if not recipe:
        raise DomainError(422, "a menu item needs at least one recipe line")
    norm: dict[int, int] = {}
    for line in recipe:
        pt_id = line["prep_type_id"]
        qty = int(line["qty"])
        if qty <= 0:
            raise DomainError(422, "recipe quantity must be positive")
        _prep_type(conn, pt_id)  # 404 if unknown
        norm[pt_id] = norm.get(pt_id, 0) + qty
    try:
        cur = conn.execute(
            "INSERT INTO menu_items (name, description) VALUES (?, ?)",
            (name, description or ""),
        )
    except sqlite3.IntegrityError:
        raise DomainError(409, f"menu item '{name}' already exists")
    menu_item_id = cur.lastrowid
    for pt_id, qty in norm.items():
        conn.execute(
            "INSERT INTO recipe_lines (menu_item_id, prep_type_id, qty) VALUES (?, ?, ?)",
            (menu_item_id, pt_id, qty),
        )
    return get_menu_item(conn, menu_item_id)


def get_menu_item(conn: sqlite3.Connection, menu_item_id: int) -> dict:
    item = _get(conn, "menu_items", menu_item_id)
    lines = conn.execute(
        """
        SELECT rl.prep_type_id, pt.name AS prep_type_name, rl.qty, pt.fixed_labels
        FROM recipe_lines rl JOIN prep_types pt ON pt.id = rl.prep_type_id
        WHERE rl.menu_item_id = ? ORDER BY rl.id
        """,
        (menu_item_id,),
    ).fetchall()
    return {
        "id": item["id"],
        "name": item["name"],
        "description": item["description"],
        "recipe": [
            {
                "prep_type_id": r["prep_type_id"],
                "prep_type_name": r["prep_type_name"],
                "qty": r["qty"],
                "fixed_labels": loads_labels(r["fixed_labels"]),
            }
            for r in lines
        ],
    }


# --------------------------------------------------------------------------- #
# orders & meals
# --------------------------------------------------------------------------- #

def place_order(conn: sqlite3.Connection, customer: str, items: list[dict]) -> dict:
    if not items:
        raise DomainError(422, "an order needs at least one item")
    cur = conn.execute(
        "INSERT INTO customer_orders (customer) VALUES (?)", (customer,)
    )
    order_id = cur.lastrowid
    meals = []
    for line in items:
        item = _get(conn, "menu_items", line["menu_item_id"])
        exclusions = line.get("exclusions", [])
        mc = conn.execute(
            "INSERT INTO meals (order_id, menu_item_id, exclusions) VALUES (?, ?, ?)",
            (order_id, item["id"], dumps_labels(exclusions)),
        )
        meals.append(mc.lastrowid)
    reallocate(conn)
    return get_order(conn, order_id)


def get_order(conn: sqlite3.Connection, order_id: int) -> dict:
    order = _get(conn, "customer_orders", order_id)
    meals = [
        get_meal_detail(conn, r["id"])
        for r in conn.execute(
            "SELECT id FROM meals WHERE order_id = ? ORDER BY id", (order_id,)
        ).fetchall()
    ]
    return {
        "mock_receipt": f"MOCK-RCP-{order_id:06d}",
        "id": order_id,
        "customer": order["customer"],
        "created_at": order["created_at"],
        "meals": meals,
    }


def get_meal_detail(conn: sqlite3.Connection, meal_id: int) -> dict:
    meal = _get(conn, "meals", meal_id)
    item = conn.execute(
        "SELECT * FROM menu_items WHERE id = ?", (meal["menu_item_id"],)
    ).fetchone()
    demand = _recipe_demand(conn, meal_id)
    unmet_loaded = _unmet_loaded(conn, meal_id)
    unmet_alloc = _unmet_alloc(conn, meal_id)
    loaded = []
    for r in conn.execute(
        """
        SELECT p.id AS portion_id, p.pot_id, po.prep_type_id, pt.name AS prep_type_name,
               po.actual_labels
        FROM portions p
        JOIN pots po ON po.id = p.pot_id
        JOIN prep_types pt ON pt.id = po.prep_type_id
        WHERE p.meal_id = ? AND p.state = 'loaded'
        ORDER BY p.id
        """,
        (meal_id,),
    ).fetchall():
        loaded.append(
            {
                "portion_id": r["portion_id"],
                "pot_id": r["pot_id"],
                "prep_type_id": r["prep_type_id"],
                "prep_type_name": r["prep_type_name"],
                "labels": loads_labels(r["actual_labels"]),
            }
        )
    reservations = [
        dict(r)
        for r in conn.execute(
            """
            SELECT rv.pot_id, rv.prep_type_id, pt.name AS prep_type_name, rv.qty
            FROM reservations rv JOIN prep_types pt ON pt.id = rv.prep_type_id
            WHERE rv.meal_id = ?
            """,
            (meal_id,),
        ).fetchall()
    ]
    discards = [
        dict(r)
        for r in conn.execute(
            "SELECT id, portion_id, reason, created_at FROM discards WHERE meal_id = ? "
            "ORDER BY id",
            (meal_id,),
        ).fetchall()
    ]
    withdrawn = [
        r["prep_type_id"]
        for r in conn.execute(
            "SELECT prep_type_id FROM withdrawn_claims WHERE meal_id = ? ORDER BY prep_type_id",
            (meal_id,),
        ).fetchall()
    ]
    lines = conn.execute(
        """
        SELECT rl.prep_type_id, pt.name AS prep_type_name, rl.qty
        FROM recipe_lines rl JOIN prep_types pt ON pt.id = rl.prep_type_id
        WHERE rl.menu_item_id = ? ORDER BY rl.id
        """,
        (meal["menu_item_id"],),
    ).fetchall()
    return {
        "id": meal["id"],
        "order_id": meal["order_id"],
        "menu_item_id": meal["menu_item_id"],
        "menu_item_name": item["name"],
        "status": meal["status"],
        "exclusions": loads_labels(meal["exclusions"]),
        "recipe": [dict(r) for r in lines],
        "shortfall": [
            {
                "prep_type_id": pt,
                "prep_type_name": _prep_type(conn, pt)["name"],
                "needed": demand[pt],
                "missing": unmet_loaded.get(pt, 0),
                "unallocated": unmet_alloc.get(pt, 0),
            }
            for pt in sorted(demand)
        ],
        "loaded_portions": loaded,
        "planned_reservations": reservations,
        "withdrawn_prep_type_ids": withdrawn,
        "discards": discards,
    }


def update_exclusions(
    conn: sqlite3.Connection, meal_id: int, exclusions: list[str]
) -> dict:
    meal = _get(conn, "meals", meal_id)
    if meal["status"] == "delivered":
        raise DomainError(409, "meal already delivered; requirements cannot be changed")
    new_excl = sorted(set(exclusions))
    conn.execute(
        "UPDATE meals SET exclusions = ? WHERE id = ?",
        (dumps_labels(new_excl), meal_id),
    )
    # Loaded but now non-compliant portions: physically in the meal, so they
    # can only be written off -- never returned to the common container.
    loaded = conn.execute(
        """
        SELECT p.id AS portion_id, po.actual_labels
        FROM portions p JOIN pots po ON po.id = p.pot_id
        WHERE p.meal_id = ? AND p.state = 'loaded'
        """,
        (meal_id,),
    ).fetchall()
    for r in loaded:
        if not _compatible(loads_labels(r["actual_labels"]), new_excl):
            conn.execute(
                "UPDATE portions SET state = 'discarded' WHERE id = ?", (r["portion_id"],)
            )
            bad = sorted(set(loads_labels(r["actual_labels"])) & set(new_excl))
            conn.execute(
                "INSERT INTO discards (portion_id, meal_id, reason) VALUES (?, ?, ?)",
                (
                    r["portion_id"],
                    meal_id,
                    f"exclusion change makes loaded portion non-compliant "
                    f"(excluded labels now present: {', '.join(bad)})",
                ),
            )
    # Reserved (not yet loaded) non-compliant portions simply get freed for
    # other meals; _prune inside reallocate handles both real portions and
    # planned-pot reservations.
    reallocate(conn)
    return get_meal_detail(conn, meal_id)


def withdraw_demand(
    conn: sqlite3.Connection, meal_id: int, prep_type_id: int | None
) -> dict:
    """Withdraw this meal's demand from pots that have not started yet.

    Only planned-pot capacity can be withdrawn; started pots run to
    completion. A withdrawal marker keeps the allocation engine from
    re-claiming planned capacity until the customer explicitly re-requests.
    """
    meal = _get(conn, "meals", meal_id)
    if meal["status"] == "delivered":
        raise DomainError(409, "meal already delivered")
    if prep_type_id is None:
        targets = list(_recipe_demand(conn, meal_id).keys())
    else:
        _prep_type(conn, prep_type_id)
        if prep_type_id not in _recipe_demand(conn, meal_id):
            raise DomainError(422, "prep type is not part of the meal's recipe")
        targets = [prep_type_id]
    rows_deleted = 0
    for pt_id in targets:
        cur = conn.execute(
            """
            DELETE FROM reservations
            WHERE meal_id = ? AND prep_type_id = ?
              AND pot_id IN (SELECT id FROM pots WHERE status = 'planned')
            """,
            (meal_id, pt_id),
        )
        rows_deleted += cur.rowcount
        conn.execute(
            "INSERT OR IGNORE INTO withdrawn_claims (meal_id, prep_type_id) "
            "VALUES (?, ?)",
            (meal_id, pt_id),
        )
    reallocate(conn)
    return {
        "meal_id": meal_id,
        "withdrawn_prep_type_ids": targets,
        "withdrawn_reservation_rows": rows_deleted,
        "meal": get_meal_detail(conn, meal_id),
    }


def rerequest_demand(
    conn: sqlite3.Connection, meal_id: int, prep_type_id: int | None
) -> dict:
    """Cancel earlier withdrawals so planned-pot capacity can be claimed again."""
    meal = _get(conn, "meals", meal_id)
    if meal["status"] == "delivered":
        raise DomainError(409, "meal already delivered")
    if prep_type_id is None:
        conn.execute("DELETE FROM withdrawn_claims WHERE meal_id = ?", (meal_id,))
    else:
        _prep_type(conn, prep_type_id)
        conn.execute(
            "DELETE FROM withdrawn_claims WHERE meal_id = ? AND prep_type_id = ?",
            (meal_id, prep_type_id),
        )
    reallocate(conn)
    return get_meal_detail(conn, meal_id)


# --------------------------------------------------------------------------- #
# pots
# --------------------------------------------------------------------------- #

def plan_pot(conn: sqlite3.Connection, prep_type_id: int, planned_qty: int) -> dict:
    _prep_type(conn, prep_type_id)
    if planned_qty <= 0:
        raise DomainError(422, "planned quantity must be positive")
    cur = conn.execute(
        "INSERT INTO pots (prep_type_id, planned_qty, status) VALUES (?, ?, 'planned')",
        (prep_type_id, planned_qty),
    )
    reallocate(conn)
    return get_pot_detail(conn, cur.lastrowid)


def start_pot(
    conn: sqlite3.Connection,
    pot_id: int,
    actual_labels: list[str],
    actual_qty: int,
) -> dict:
    pot = _get(conn, "pots", pot_id)
    if pot["status"] != "planned":
        raise DomainError(409, f"pot {pot_id} already started (status={pot['status']})")
    if actual_qty <= 0:
        raise DomainError(422, "actual quantity must be positive")
    fixed = _fixed_labels(conn, pot["prep_type_id"])
    missing = sorted(set(fixed) - set(actual_labels))
    if missing:
        raise DomainError(
            422,
            f"actual labels must include all fixed labels of the prep type; "
            f"missing: {', '.join(missing)}",
        )
    labels = sorted(set(actual_labels))
    # Lock labels and quantity together; immutable from now on.
    conn.execute(
        """
        UPDATE pots
        SET status = 'active', actual_qty = ?, actual_labels = ?,
            started_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')
        WHERE id = ?
        """,
        (actual_qty, dumps_labels(labels), pot_id),
    )
    for seq in range(1, actual_qty + 1):
        conn.execute(
            "INSERT INTO portions (pot_id, seq, state) VALUES (?, ?, 'container')",
            (pot_id, seq),
        )
    # Convert planned reservations into real portion holds. Non-compliant or
    # no-longer-needed claims are dropped so the portions join the free pool.
    reservations = conn.execute(
        "SELECT * FROM reservations WHERE pot_id = ? ORDER BY meal_id", (pot_id,)
    ).fetchall()
    for rv in reservations:
        meal = conn.execute(
            "SELECT status, exclusions FROM meals WHERE id = ?", (rv["meal_id"],)
        ).fetchone()
        ok = (
            meal is not None
            and meal["status"] == "open"
            and _compatible(labels, loads_labels(meal["exclusions"]))
        )
        if ok:
            demand = _recipe_demand(conn, rv["meal_id"]).get(rv["prep_type_id"], 0)
            need = max(
                0, demand - _held_real_count(conn, rv["meal_id"], rv["prep_type_id"])
            )
            ok = need > 0
            qty = min(rv["qty"], need)
        else:
            qty = 0
        if ok and qty > 0:
            free_portions = conn.execute(
                "SELECT id FROM portions WHERE pot_id = ? AND state = 'container' "
                "AND meal_id IS NULL ORDER BY seq LIMIT ?",
                (pot_id, qty),
            ).fetchall()
            for fp in free_portions:
                conn.execute(
                    "UPDATE portions SET meal_id = ? WHERE id = ?",
                    (rv["meal_id"], fp["id"]),
                )
    conn.execute("DELETE FROM reservations WHERE pot_id = ?", (pot_id,))
    reallocate(conn)
    return get_pot_detail(conn, pot_id)


def complete_pot(conn: sqlite3.Connection, pot_id: int) -> dict:
    pot = _get(conn, "pots", pot_id)
    if pot["status"] != "active":
        raise DomainError(409, f"pot {pot_id} is not active (status={pot['status']})")
    conn.execute(
        "UPDATE pots SET status = 'done', "
        "completed_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id = ?",
        (pot_id,),
    )
    reallocate(conn)
    return get_pot_detail(conn, pot_id)


def get_pot_detail(conn: sqlite3.Connection, pot_id: int) -> dict:
    pot = _get(conn, "pots", pot_id)
    pt = _prep_type(conn, pot["prep_type_id"])
    portions = [
        {
            "portion_id": r["id"],
            "seq": r["seq"],
            "state": r["state"],
            "meal_id": r["meal_id"],
        }
        for r in conn.execute(
            "SELECT * FROM portions WHERE pot_id = ? ORDER BY seq", (pot_id,)
        ).fetchall()
    ]
    reserved_capacity = conn.execute(
        "SELECT COALESCE(SUM(qty),0) AS c FROM reservations WHERE pot_id = ?",
        (pot_id,),
    ).fetchone()["c"]
    if pot["status"] == "planned":
        unallocated = pot["planned_qty"] - reserved_capacity
        unallocated_portion_ids: list[int] = []
    else:
        unallocated_portion_ids = [
            r["id"]
            for r in conn.execute(
                "SELECT id FROM portions WHERE pot_id = ? AND state = 'container' "
                "AND meal_id IS NULL ORDER BY seq",
                (pot_id,),
            ).fetchall()
        ]
        unallocated = len(unallocated_portion_ids)
    return {
        "id": pot["id"],
        "prep_type_id": pot["prep_type_id"],
        "prep_type_name": pt["name"],
        "status": pot["status"],
        "planned_qty": pot["planned_qty"],
        "actual_qty": pot["actual_qty"],
        "fixed_labels": loads_labels(pt["fixed_labels"]),
        "actual_labels": loads_labels(pot["actual_labels"]),
        "reserved_capacity": reserved_capacity,
        "unallocated": unallocated,
        "unallocated_portion_ids": unallocated_portion_ids,
        "started_at": pot["started_at"],
        "completed_at": pot["completed_at"],
        "portions": portions,
    }


def list_pots(conn: sqlite3.Connection) -> list[dict]:
    return [
        get_pot_detail(conn, r["id"])
        for r in conn.execute("SELECT id FROM pots ORDER BY id").fetchall()
    ]


# --------------------------------------------------------------------------- #
# portion handling & delivery
# --------------------------------------------------------------------------- #

def load_portion(
    conn: sqlite3.Connection,
    meal_id: int,
    portion_id: int | None = None,
    prep_type_id: int | None = None,
) -> dict:
    meal = _get(conn, "meals", meal_id)
    if meal["status"] == "delivered":
        raise DomainError(409, "meal already delivered")
    exclusions = loads_labels(meal["exclusions"])
    demand = _recipe_demand(conn, meal_id)

    if portion_id is not None:
        portion = _get(conn, "portions", portion_id)
        pot = _get(conn, "pots", portion["pot_id"])
        if portion["state"] != "container":
            raise DomainError(409, f"portion {portion_id} is not in the common container")
        if pot["status"] != "done":
            raise DomainError(409, "only portions from completed pots can be loaded")
        if portion["meal_id"] is not None and portion["meal_id"] != meal_id:
            raise DomainError(409, f"portion {portion_id} is reserved for another meal")
        if pot["prep_type_id"] not in demand:
            raise DomainError(422, "this prep type is not part of the meal's recipe")
        loaded = _loaded_counts(conn, meal_id).get(pot["prep_type_id"], 0)
        if loaded >= demand[pot["prep_type_id"]]:
            raise DomainError(409, "meal already holds enough loaded portions of this type")
        labels = loads_labels(pot["actual_labels"])
        if not _compatible(labels, exclusions):
            raise DomainError(
                422,
                f"portion labels {labels} conflict with exclusions {exclusions}",
            )
        chosen = portion
    else:
        # Auto-pick: earliest compatible free portion of a type still needed.
        candidates = []
        types_needed = [
            pt for pt, miss in _unmet_loaded(conn, meal_id).items() if miss > 0
        ]
        if prep_type_id is not None:
            if prep_type_id not in demand:
                raise DomainError(422, "prep type is not part of the meal's recipe")
            types_needed = [prep_type_id] if prep_type_id in types_needed else []
        for pt_id in types_needed:
            rows = conn.execute(
                """
                SELECT p.* FROM portions p
                JOIN pots po ON po.id = p.pot_id
                WHERE po.prep_type_id = ? AND po.status = 'done'
                  AND p.state = 'container'
                  AND (p.meal_id IS NULL OR p.meal_id = ?)
                ORDER BY po.id, p.seq
                """,
                (pt_id, meal_id),
            ).fetchall()
            for r in rows:
                pot = _get(conn, "pots", r["pot_id"])
                if _compatible(loads_labels(pot["actual_labels"]), exclusions):
                    candidates.append(r)
                    break
        if not candidates:
            raise DomainError(409, "no compatible completed portion available to load")
        chosen = candidates[0]

    conn.execute(
        "UPDATE portions SET state = 'loaded', meal_id = ? WHERE id = ?",
        (meal_id, chosen["id"]),
    )
    reallocate(conn)
    return get_meal_detail(conn, meal_id)


def discard_portion(conn: sqlite3.Connection, portion_id: int, reason: str) -> dict:
    portion = _get(conn, "portions", portion_id)
    if portion["state"] != "loaded":
        raise DomainError(
            409, "only a portion already loaded into a meal can be discarded"
        )
    if not reason or not reason.strip():
        raise DomainError(422, "a discard reason is required")
    conn.execute(
        "UPDATE portions SET state = 'discarded' WHERE id = ?", (portion_id,)
    )
    conn.execute(
        "INSERT INTO discards (portion_id, meal_id, reason) VALUES (?, ?, ?)",
        (portion_id, portion["meal_id"], reason.strip()),
    )
    reallocate(conn)
    return {
        "portion_id": portion_id,
        "meal_id": portion["meal_id"],
        "state": "discarded",
        "reason": reason.strip(),
    }


def deliver_meal(conn: sqlite3.Connection, meal_id: int) -> dict:
    meal = _get(conn, "meals", meal_id)
    if meal["status"] == "delivered":
        raise DomainError(409, "meal already delivered")
    exclusions = loads_labels(meal["exclusions"])
    demand = _recipe_demand(conn, meal_id)
    problems: list[str] = []
    for pt_id, qty in demand.items():
        rows = conn.execute(
            """
            SELECT p.id, po.actual_labels, po.status
            FROM portions p JOIN pots po ON po.id = p.pot_id
            WHERE p.meal_id = ? AND p.state = 'loaded' AND po.prep_type_id = ?
            """,
            (meal_id, pt_id),
        ).fetchall()
        compliant = [
            r for r in rows
            if r["status"] == "done"
            and _compatible(loads_labels(r["actual_labels"]), exclusions)
        ]
        if len(compliant) < qty:
            name = _prep_type(conn, pt_id)["name"]
            problems.append(
                f"{name}: needs {qty} compliant loaded portion(s), has {len(compliant)}"
            )
    if problems:
        raise DomainError(409, "meal not ready for delivery: " + "; ".join(problems))

    # Release everything still only reserved (never loaded) for other meals.
    conn.execute(
        "DELETE FROM reservations WHERE meal_id = ?", (meal_id,)
    )
    conn.execute("DELETE FROM withdrawn_claims WHERE meal_id = ?", (meal_id,))
    conn.execute(
        "UPDATE portions SET meal_id = NULL WHERE meal_id = ? AND state = 'container'",
        (meal_id,),
    )
    conn.execute("UPDATE meals SET status = 'delivered' WHERE id = ?", (meal_id,))
    reallocate(conn)
    detail = get_meal_detail(conn, meal_id)
    detail["mock_delivery_receipt"] = f"MOCK-DEL-{meal_id:06d}"
    return detail
