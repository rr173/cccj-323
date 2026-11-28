"""Tests for received-batch provenance and quarantine orders.

Covers the isolation workflow:

* receiving registers a unique batch number with a positive quantity;
* pot starts may declare real material (batch units + whole source portions),
  atomically validated, with every produced portion inheriting all sources;
* declaration-free starts keep unregistered provenance, and a pot mixing both
  kinds of facts retains both;
* one open quarantine order forbids the batch and everything made from it
  (directly or indirectly): no use, reservation, loading, investment,
  delivery or availability listing;
* quarantine snapshots freeze the trace at open time and never change on
  lift or later deliveries, distinguishing hits from undeterminable receipts.
"""


def _catalog(client):
    base = client.post(
        "/prep-types", json={"name": "base", "fixed_labels": ["flour"]}
    ).json()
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


def _start(client, pot_id, labels, qty, batch_inputs=None, portion_inputs=None):
    return client.post(
        f"/pots/{pot_id}/start",
        json={
            "actual_labels": labels,
            "actual_qty": qty,
            "batch_inputs": batch_inputs or [],
            "portion_inputs": portion_inputs or [],
        },
    )


def _full_meal(client, item, *, sauce_pot_id, base_pot_id):
    """Order, complete both pots, load the recipe and deliver the meal."""
    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]
    client.post(f"/pots/{sauce_pot_id}/complete")
    client.post(f"/pots/{base_pot_id}/complete")
    client.post(f"/meals/{meal_id}/load", json={})
    client.post(f"/meals/{meal_id}/load", json={})
    delivery = client.post(f"/meals/{meal_id}/deliver")
    assert delivery.status_code == 200
    return meal_id, delivery


# --------------------------------------------------------------------------- #
# receiving
# --------------------------------------------------------------------------- #

def test_receive_batch_unique_number_and_positive_qty(client):
    r = client.post("/batches", json={"batch_no": "B-1", "qty_received": 10})
    assert r.status_code == 201
    batch = r.json()
    assert batch["batch_no"] == "B-1"
    assert batch["qty_received"] == 10 and batch["qty_available"] == 10
    assert batch["quarantined"] is False

    r = client.post("/batches", json={"batch_no": "B-1", "qty_received": 1})
    assert r.status_code == 409
    r = client.post("/batches", json={"batch_no": "B-2", "qty_received": 0})
    assert r.status_code == 422
    r = client.post("/batches", json={"batch_no": "   ", "qty_received": 1})
    assert r.status_code == 422


# --------------------------------------------------------------------------- #
# pot starts with declared material
# --------------------------------------------------------------------------- #

def test_start_consumes_batch_units_and_inherits_sources(client):
    base, sauce, item = _catalog(client)
    batch = client.post(
        "/batches", json={"batch_no": "B-1", "qty_received": 10}
    ).json()

    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 2}
    ).json()
    r = _start(client, pot["id"], ["soy"], 2, batch_inputs=[{"batch_id": batch["id"], "qty": 3}])
    assert r.status_code == 200
    detail = r.json()
    assert detail["provenance_registered"] is True
    assert detail["sources"]["batch_inputs"] == [
        {"batch_id": batch["id"], "batch_no": "B-1", "qty": 3}
    ]
    assert detail["quarantine_verdict"] == "clear"
    # every produced portion inherits the same source verdict
    assert {p["quarantine_verdict"] for p in detail["portions"]} == {"clear"}
    # batch stock is reduced by the declared units
    stored = client.get(f"/batches/{batch['id']}").json()
    assert stored["qty_used"] == 3 and stored["qty_available"] == 7


def test_insufficient_batch_makes_whole_start_ineffective(client):
    base, sauce, item = _catalog(client)
    batch = client.post(
        "/batches", json={"batch_no": "B-1", "qty_received": 2}
    ).json()
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    r = _start(client, pot["id"], [], 1, batch_inputs=[{"batch_id": batch["id"], "qty": 3}])
    assert r.status_code == 409
    # nothing landed: pot stays planned, no portions, batch untouched
    detail = client.get(f"/pots/{pot['id']}").json()
    assert detail["status"] == "planned" and detail["portions"] == []
    assert client.get(f"/batches/{batch['id']}").json()["qty_available"] == 2

    # unknown batch / duplicate declaration lines rejected too
    r = _start(client, pot["id"], [], 1, batch_inputs=[{"batch_id": 999, "qty": 1}])
    assert r.status_code == 404
    r = _start(
        client, pot["id"], [], 1,
        batch_inputs=[
            {"batch_id": batch["id"], "qty": 1},
            {"batch_id": batch["id"], "qty": 1},
        ],
    )
    assert r.status_code == 422


def test_only_free_container_portions_can_be_invested(client):
    base, sauce, item = _catalog(client)
    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]

    # source pot with two sauce portions; the engine reserves the first one
    src = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 2}
    ).json()
    _start(client, src["id"], [], 2)
    src = client.get(f"/pots/{src['id']}").json()
    reserved = next(p for p in src["portions"] if p["meal_id"] == meal_id)
    free = next(p for p in src["portions"] if p["meal_id"] is None)

    # reserved portion cannot be invested; whole start is rejected
    target = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    r = _start(
        client, target["id"], [], 1,
        portion_inputs=[{"portion_id": reserved["portion_id"]}],
    )
    assert r.status_code == 409
    assert client.get(f"/pots/{target['id']}").json()["status"] == "planned"

    # the free portion can be invested and is then consumed forever
    r = _start(
        client, target["id"], [], 1,
        portion_inputs=[{"portion_id": free["portion_id"]}],
    )
    assert r.status_code == 200
    src = client.get(f"/pots/{src['id']}").json()
    invested = next(p for p in src["portions"] if p["portion_id"] == free["portion_id"])
    assert invested["state"] == "invested"
    # cannot be loaded into a meal ...
    r = client.post(
        f"/meals/{meal_id}/load", json={"portion_id": free["portion_id"]}
    )
    assert r.status_code == 409
    # ... nor invested a second time
    other = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    r = _start(
        client, other["id"], [], 1,
        portion_inputs=[{"portion_id": free["portion_id"]}],
    )
    assert r.status_code == 409


def test_legacy_and_declaration_free_starts_keep_unregistered_provenance(client):
    base, sauce, item = _catalog(client)
    batch = client.post(
        "/batches", json={"batch_no": "B-1", "qty_received": 5}
    ).json()

    # a start with no material declaration stays unregistered
    legacy = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    _start(client, legacy["id"], [], 1)
    legacy = client.get(f"/pots/{legacy['id']}").json()
    assert legacy["provenance_registered"] is False
    assert legacy["quarantine_verdict"] == "undeterminable"

    # a pot using a registered batch AND a portion from the unregistered pot
    # retains both facts: known batch plus unregistered provenance.
    client.post(f"/pots/{legacy['id']}/complete")
    free_pid = legacy["portions"][0]["portion_id"]
    mixed = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    r = _start(
        client, mixed["id"], [], 1,
        batch_inputs=[{"batch_id": batch["id"], "qty": 1}],
        portion_inputs=[{"portion_id": free_pid}],
    )
    assert r.status_code == 200
    mixed = client.get(f"/pots/{mixed['id']}").json()
    assert len(mixed["sources"]["batch_inputs"]) == 1
    assert len(mixed["sources"]["portion_inputs"]) == 1
    # known source present, but an unregistered path means undeterminable,
    # not "clear" -- both facts are kept.
    assert mixed["quarantine_verdict"] == "undeterminable"


# --------------------------------------------------------------------------- #
# quarantine: blocking behaviour
# --------------------------------------------------------------------------- #

def _chain(client, sauce, item):
    """Build batch -> pot A (2 portions) -> pot B (invests one portion)."""
    batch = client.post(
        "/batches", json={"batch_no": "B-1", "qty_received": 10}
    ).json()
    pot_a = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 2}
    ).json()
    _start(
        client, pot_a["id"], ["soy"], 2,
        batch_inputs=[{"batch_id": batch["id"], "qty": 4}],
    )
    client.post(f"/pots/{pot_a['id']}/complete")
    pot_a = client.get(f"/pots/{pot_a['id']}").json()
    free_pid = pot_a["unallocated_portion_ids"][0]

    pot_b = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    _start(
        client, pot_b["id"], ["soy"], 1,
        portion_inputs=[{"portion_id": free_pid}],
    )
    client.post(f"/pots/{pot_b['id']}/complete")
    return batch, pot_a, pot_b


def test_quarantine_blocks_direct_and_indirect_portions_everywhere(client):
    base, sauce, item = _catalog(client)
    batch, pot_a, pot_b = _chain(client, sauce, item)
    b_portion = client.get(f"/pots/{pot_b['id']}").json()["portions"][0]

    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]

    q = client.post(f"/batches/{batch['id']}/quarantine")
    assert q.status_code == 201
    order_detail = q.json()
    # both the direct pot and the indirectly built pot were traced as hits
    assert {p["pot_id"] for p in order_detail["trace_pots"]} >= {
        pot_a["id"], pot_b["id"]
    }
    assert all(p["verdict"] == "hit" for p in order_detail["trace_pots"])

    # batch itself is flagged
    assert client.get(f"/batches/{batch['id']}").json()["quarantined"] is True

    # quarantined portions are not usable stock
    pot_a = client.get(f"/pots/{pot_a['id']}").json()
    pot_b = client.get(f"/pots/{pot_b['id']}").json()
    assert pot_a["unallocated"] == 0 and pot_a["unallocated_portion_ids"] == []
    assert pot_b["unallocated"] == 0
    assert pot_a["quarantine_verdict"] == "quarantined"
    assert pot_b["quarantine_verdict"] == "quarantined"

    # cannot load explicitly or via auto-pick
    free_a = next(p for p in pot_a["portions"] if p["state"] == "container")
    r = client.post(
        f"/meals/{meal_id}/load", json={"portion_id": free_a["portion_id"]}
    )
    assert r.status_code == 409
    r = client.post(f"/meals/{meal_id}/load", json={"prep_type_id": sauce["id"]})
    assert r.status_code == 409

    # cannot invest a quarantined portion into a new pot
    new_pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    r = _start(
        client, new_pot["id"], [], 1,
        portion_inputs=[{"portion_id": b_portion["portion_id"]}],
    )
    assert r.status_code == 409

    # cannot start a pot consuming units of the quarantined batch
    r = _start(
        client, new_pot["id"], [], 1,
        batch_inputs=[{"batch_id": batch["id"], "qty": 1}],
    )
    assert r.status_code == 409


def test_quarantine_releases_only_reservations_and_blocks_delivery(client):
    base, sauce, item = _catalog(client)
    batch, pot_a, pot_b = _chain(client, sauce, item)

    # a base pot so the meal can be fully loaded apart from the sauce issue
    base_pot = client.post(
        "/pots", json={"prep_type_id": base["id"], "planned_qty": 1}
    ).json()
    _start(client, base_pot["id"], ["flour"], 1)
    client.post(f"/pots/{base_pot['id']}/complete")

    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]

    # before quarantine the free sauce portion is reserved by acceptance order
    pot_a = client.get(f"/pots/{pot_a['id']}").json()
    reserved = next(p for p in pot_a["portions"] if p["meal_id"] == meal_id)

    client.post(f"/batches/{batch['id']}/quarantine")
    pot_a = client.get(f"/pots/{pot_a['id']}").json()
    freed = next(p for p in pot_a["portions"] if p["portion_id"] == reserved["portion_id"])
    # reservation released, portion remains in the container
    assert freed["meal_id"] is None and freed["state"] == "container"

    # another meal must not be allocated the quarantined portion either
    order2 = client.post(
        "/orders",
        json={"customer": "Bo", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal2 = order2["meals"][0]["id"]
    pot_a = client.get(f"/pots/{pot_a['id']}").json()
    assert all(p["meal_id"] is None for p in pot_a["portions"])
    sauce_short = next(
        s for s in client.get(f"/meals/{meal2}").json()["shortfall"]
        if s["prep_type_name"] == "sauce"
    )
    assert sauce_short["unallocated"] == 1

    # now load a quarantined portion before... it must be refused even when
    # it sits free in the container
    r = client.post(
        f"/meals/{meal_id}/load", json={"portion_id": reserved["portion_id"]}
    )
    assert r.status_code == 409

    # simulate a portion that was loaded before the quarantine opened:
    # quarantine cannot unload it, but delivery must refuse it.
    client.post(f"/quarantine-orders/{client.get('/quarantine-orders').json()[0]['id']}/lift")
    r = client.post(
        f"/meals/{meal_id}/load", json={"portion_id": reserved["portion_id"]}
    )
    assert r.status_code == 200
    client.post(f"/meals/{meal_id}/load", json={"prep_type_id": base["id"]})
    client.post(f"/batches/{batch['id']}/quarantine")
    detail = client.get(f"/meals/{meal_id}").json()
    loaded_sauce = next(
        p for p in detail["loaded_portions"] if p["prep_type_name"] == "sauce"
    )
    # physically retained ...
    assert loaded_sauce["quarantine_verdict"] == "quarantined"
    # ... but cannot be delivered
    r = client.post(f"/meals/{meal_id}/deliver")
    assert r.status_code == 409 and "quarantined" in r.json()["detail"]


def test_independent_orders_and_lift_restores_allocation(client):
    base, sauce, item = _catalog(client)
    batch, pot_a, pot_b = _chain(client, sauce, item)

    order1 = client.post(f"/batches/{batch['id']}/quarantine").json()
    order2 = client.post(f"/batches/{batch['id']}/quarantine").json()
    assert order1["id"] != order2["id"]

    # lifting one order does not lift the other
    r = client.post(f"/quarantine-orders/{order1['id']}/lift")
    assert r.status_code == 200 and r.json()["status"] == "lifted"
    assert client.get(f"/batches/{batch['id']}").json()["quarantined"] is True
    pot_a = client.get(f"/pots/{pot_a['id']}").json()
    assert pot_a["quarantine_verdict"] == "quarantined"

    # cannot lift twice
    r = client.post(f"/quarantine-orders/{order1['id']}/lift")
    assert r.status_code == 409

    # once every order is lifted, free container portions rejoin allocation
    client.post(f"/quarantine-orders/{order2['id']}/lift")
    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]
    pot_a = client.get(f"/pots/{pot_a['id']}").json()
    assert any(p["meal_id"] == meal_id for p in pot_a["portions"])
    assert pot_a["quarantine_verdict"] == "clear"
    # and the batch can be consumed by new starts again
    new_pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    r = _start(
        client, new_pot["id"], [], 1,
        batch_inputs=[{"batch_id": batch["id"], "qty": 1}],
    )
    assert r.status_code == 200


def test_quarantined_pot_can_complete_but_its_portions_stay_blocked(client):
    base, sauce, item = _catalog(client)
    batch = client.post(
        "/batches", json={"batch_no": "B-1", "qty_received": 5}
    ).json()
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    _start(
        client, pot["id"], [], 1,
        batch_inputs=[{"batch_id": batch["id"], "qty": 1}],
    )
    # quarantine while the pot is still active: completion is allowed
    client.post(f"/batches/{batch['id']}/quarantine")
    r = client.post(f"/pots/{pot['id']}/complete")
    assert r.status_code == 200
    detail = client.get(f"/pots/{pot['id']}").json()
    assert detail["status"] == "done"
    assert detail["unallocated"] == 0  # but it is not usable stock


# --------------------------------------------------------------------------- #
# quarantine snapshots
# --------------------------------------------------------------------------- #

def test_snapshot_lists_hit_pots_and_hit_delivery_receipt_portions(client):
    base, sauce, item = _catalog(client)
    batch, pot_a, pot_b = _chain(client, sauce, item)

    base_pot = client.post(
        "/pots", json={"prep_type_id": base["id"], "planned_qty": 1}
    ).json()
    _start(client, base_pot["id"], ["flour"], 1)

    meal_id, delivery = _full_meal(
        client, item, sauce_pot_id=pot_a["id"], base_pot_id=base_pot["id"]
    )
    delivered_sauce = next(
        p for p in delivery.json()["loaded_portions"]
        if p["prep_type_name"] == "sauce"
    )

    q = client.post(f"/batches/{batch['id']}/quarantine").json()
    # pots traced at open time
    hit_pot_ids = {p["pot_id"] for p in q["trace_pots"] if p["verdict"] == "hit"}
    assert pot_a["id"] in hit_pot_ids and pot_b["id"] in hit_pot_ids
    # the delivered receipt appears, listing only the hit portion
    assert len(q["delivery_receipts"]) == 1
    receipt = q["delivery_receipts"][0]
    assert receipt["meal_id"] == meal_id
    assert receipt["verdict"] == "hit"
    assert [p["portion_id"] for p in receipt["hit_portions"]] == [
        delivered_sauce["portion_id"]
    ]

    # lifting and further deliveries never rewrite the frozen snapshot
    client.post(f"/quarantine-orders/{q['id']}/lift")
    # a later, clean delivery must not appear in the old order's snapshot
    base_pot2 = client.post(
        "/pots", json={"prep_type_id": base["id"], "planned_qty": 1}
    ).json()
    _start(client, base_pot2["id"], ["flour"], 1)
    _full_meal(client, item, sauce_pot_id=pot_b["id"], base_pot_id=base_pot2["id"])
    frozen = client.get(f"/quarantine-orders/{q['id']}").json()
    assert len(frozen["delivery_receipts"]) == 1
    assert frozen["delivery_receipts"][0]["meal_id"] == meal_id
    assert [p["pot_id"] for p in frozen["trace_pots"]] == sorted(
        p["pot_id"] for p in q["trace_pots"]
    )


def test_snapshot_marks_undeterminable_receipts_without_hit_portions(client):
    base, sauce, item = _catalog(client)
    # a clean registered batch that will be quarantined
    clean_batch = client.post(
        "/batches", json={"batch_no": "B-clean", "qty_received": 5}
    ).json()

    # sauce pot with unregistered provenance (no material declaration)
    unknown_pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    _start(client, unknown_pot["id"], [], 1)
    base_pot = client.post(
        "/pots", json={"prep_type_id": base["id"], "planned_qty": 1}
    ).json()
    _start(client, base_pot["id"], ["flour"], 1)
    meal_id, _ = _full_meal(
        client, item, sauce_pot_id=unknown_pot["id"], base_pot_id=base_pot["id"]
    )

    # a pot that genuinely uses the clean batch, delivered in a second receipt
    known_pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    _start(
        client, known_pot["id"], [], 1,
        batch_inputs=[{"batch_id": clean_batch["id"], "qty": 1}],
    )
    base_pot2 = client.post(
        "/pots", json={"prep_type_id": base["id"], "planned_qty": 1}
    ).json()
    _start(client, base_pot2["id"], ["flour"], 1)
    meal2_id, delivery2 = _full_meal(
        client, item, sauce_pot_id=known_pot["id"], base_pot_id=base_pot2["id"]
    )
    hit_pid = next(
        p["portion_id"] for p in delivery2.json()["loaded_portions"]
        if p["prep_type_name"] == "sauce"
    )

    q = client.post(f"/batches/{clean_batch['id']}/quarantine").json()
    by_meal = {r["meal_id"]: r for r in q["delivery_receipts"]}
    # receipt 1: no proven hit, but delivered portions have unregistered source
    assert by_meal[meal_id]["verdict"] == "unknown"
    assert by_meal[meal_id]["hit_portions"] == []
    # receipt 2: proven hit with the exact portion listed
    assert by_meal[meal2_id]["verdict"] == "hit"
    assert [p["portion_id"] for p in by_meal[meal2_id]["hit_portions"]] == [hit_pid]
    # unregistered pots appear as unknown in the pot trace
    pot_verdicts = {p["pot_id"]: p["verdict"] for p in q["trace_pots"]}
    assert pot_verdicts[unknown_pot["id"]] == "unknown"
    assert pot_verdicts[known_pot["id"]] == "hit"


def test_reserved_and_discarded_portions_are_not_receipt_hits(client):
    base, sauce, item = _catalog(client)
    batch = client.post(
        "/batches", json={"batch_no": "B-1", "qty_received": 5}
    ).json()
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 2}
    ).json()
    _start(
        client, pot["id"], ["soy"], 2,
        batch_inputs=[{"batch_id": batch["id"], "qty": 2}],
    )
    client.post(f"/pots/{pot['id']}/complete")

    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]
    pot = client.get(f"/pots/{pot['id']}").json()
    # one portion reserved only (never loaded), the other loaded then discarded
    reserved = next(p for p in pot["portions"] if p["meal_id"] == meal_id)
    free = next(p for p in pot["portions"] if p["meal_id"] is None)
    client.post(f"/meals/{meal_id}/load", json={"portion_id": free["portion_id"]})
    client.post(
        f"/portions/{free['portion_id']}/discard", json={"reason": "spilled"}
    )

    q = client.post(f"/batches/{batch['id']}/quarantine").json()
    # no delivered receipt at all: reservations and discards are not hits
    assert q["delivery_receipts"] == []
    # the pot itself is still traced
    assert [p["pot_id"] for p in q["trace_pots"]] == [pot["id"]]
    # and the reserved portion was released by the quarantine
    pot = client.get(f"/pots/{pot['id']}").json()
    portion = next(p for p in pot["portions"] if p["portion_id"] == reserved["portion_id"])
    assert portion["meal_id"] is None


def test_undeterminable_portions_are_not_auto_blocked_but_are_excluded_from_hits(client):
    base, sauce, item = _catalog(client)
    batch = client.post(
        "/batches", json={"batch_no": "B-1", "qty_received": 5}
    ).json()
    # unregistered sauce pot: undeterminable, but still usable stock
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    _start(client, pot["id"], [], 1)
    client.post(f"/pots/{pot['id']}/complete")
    # quarantine an unrelated registered batch
    client.post(f"/batches/{batch['id']}/quarantine")
    detail = client.get(f"/pots/{pot['id']}").json()
    assert detail["quarantine_verdict"] == "undeterminable"
    assert detail["unallocated"] == 1  # still listed as available


def test_concurrent_quarantine_and_start_resolved_by_acceptance_order(client):
    import threading

    base, sauce, item = _catalog(client)
    batch = client.post(
        "/batches", json={"batch_no": "B-1", "qty_received": 5}
    ).json()
    # many planned pots racing: each thread either starts one with the batch
    # or quarantines it. No start may partially apply, and the final state
    # must be internally consistent.
    pot_ids = [
        client.post(
            "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
        ).json()["id"]
        for _ in range(6)
    ]
    errors: list[Exception] = []
    barrier = threading.Barrier(len(pot_ids) + 1)

    def worker(idx: int):
        pot_id = pot_ids[idx]
        try:
            barrier.wait()
            if idx % 2 == 0:
                _start(
                    client, pot_id, [], 1,
                    batch_inputs=[{"batch_id": batch["id"], "qty": 1}],
                )
            else:
                client.post(f"/batches/{batch['id']}/quarantine")
        except Exception as exc:  # pragma: no cover - diagnostic only
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(len(pot_ids))]
    for t in threads:
        t.start()
    barrier.wait()
    for t in threads:
        t.join()
    assert not errors

    stored = client.get(f"/batches/{batch['id']}").json()
    # batch units were never over-consumed regardless of interleaving
    assert stored["qty_used"] <= stored["qty_received"]
    # every started pot is internally complete: either fully active/done with
    # its declaration, or still untouched and planned (never half-started)
    for pot_id in pot_ids:
        detail = client.get(f"/pots/{pot_id}").json()
        if detail["status"] == "planned":
            assert detail["portions"] == []
            assert detail["sources"] == {"batch_inputs": [], "portion_inputs": []}
        else:
            assert len(detail["portions"]) == detail["actual_qty"] == 1
            assert detail["sources"]["batch_inputs"][0]["qty"] == 1
    # once any quarantine order is open, a fresh start using the batch fails
    if stored["quarantined"]:
        extra = client.post(
            "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
        ).json()
        r = _start(
            client, extra["id"], [], 1,
            batch_inputs=[{"batch_id": batch["id"], "qty": 1}],
        )
        assert r.status_code == 409
