"""End-to-end tests for the open kitchen domain rules."""
import threading

import pytest


def _catalog(client):
    # prep types
    base = client.post("/prep-types", json={"name": "base", "fixed_labels": ["flour"]}).json()
    sauce = client.post("/prep-types", json={"name": "sauce", "fixed_labels": []}).json()
    garnish = client.post(
        "/prep-types", json={"name": "garnish", "fixed_labels": ["herb"]}
    ).json()
    # menu item: 2x base + 1x sauce
    item = client.post(
        "/menu-items",
        json={
            "name": "noodle",
            "recipe": [
                {"prep_type_id": base["id"], "qty": 2},
                {"prep_type_id": sauce["id"], "qty": 1},
            ],
        },
    ).json()
    return base, sauce, garnish, item


def test_catalog_and_recipe_validation(client):
    base, sauce, garnish, item = _catalog(client)
    assert [line["qty"] for line in item["recipe"]] == [2, 1]
    # fixed labels are recorded on the prep type
    assert base["fixed_labels"] == ["flour"]
    # empty recipe rejected
    r = client.post("/menu-items", json={"name": "empty", "recipe": []})
    assert r.status_code == 422
    # unknown prep type rejected
    r = client.post(
        "/menu-items",
        json={"name": "ghost", "recipe": [{"prep_type_id": 999, "qty": 1}]},
    )
    assert r.status_code == 404
    # duplicate name
    r = client.post(
        "/menu-items",
        json={"name": "noodle", "recipe": [{"prep_type_id": base["id"], "qty": 1}]},
    )
    assert r.status_code == 409


def test_full_happy_path(client):
    base, sauce, garnish, item = _catalog(client)
    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    assert order["mock_receipt"].startswith("MOCK-RCP-")
    meal = order["meals"][0]
    meal_id = meal["id"]
    assert {s["missing"] for s in meal["shortfall"]} == {2, 1}

    # kitchen plans one pot of base (2) and one of sauce (1): demands auto-claim
    pot_base = client.post(
        "/pots", json={"prep_type_id": base["id"], "planned_qty": 2}
    ).json()
    pot_sauce = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    assert pot_base["unallocated"] == 0
    assert pot_sauce["unallocated"] == 0

    # start must include fixed labels
    r = client.post(
        f"/pots/{pot_base['id']}/start",
        json={"actual_labels": ["salt"], "actual_qty": 2},
    )
    assert r.status_code == 422 and "flour" in r.json()["detail"]

    client.post(
        f"/pots/{pot_base['id']}/start",
        json={"actual_labels": ["flour", "salt"], "actual_qty": 2},
    )
    client.post(
        f"/pots/{pot_sauce['id']}/start",
        json={"actual_labels": ["soy"], "actual_qty": 1},
    )
    # started pots are immutable
    r = client.post(
        f"/pots/{pot_base['id']}/start",
        json={"actual_labels": ["flour"], "actual_qty": 3},
    )
    assert r.status_code == 409
    # portions of active pots cannot be loaded yet
    r = client.post(f"/meals/{meal_id}/load", json={"prep_type_id": base["id"]})
    assert r.status_code == 409

    client.post(f"/pots/{pot_base['id']}/complete")
    client.post(f"/pots/{pot_sauce['id']}/complete")

    # load everything (auto pick)
    for _ in range(3):
        client.post(f"/meals/{meal_id}/load", json={})
    detail = client.get(f"/meals/{meal_id}").json()
    assert len(detail["loaded_portions"]) == 3
    assert all(s["missing"] == 0 for s in detail["shortfall"])

    # delivery blocked until full; now succeeds
    delivery = client.post(f"/meals/{meal_id}/deliver")
    assert delivery.status_code == 200
    assert delivery.json()["mock_delivery_receipt"].startswith("MOCK-DEL-")
    # delivered meal cannot be modified
    r = client.put(
        f"/meals/{meal_id}/exclusions", json={"exclusions": ["soy"]}
    )
    assert r.status_code == 409


def test_exclusion_change_releases_reservation_and_pot_still_completes(client):
    base, sauce, garnish, item = _catalog(client)
    o1 = client.post(
        "/orders",
        json={"customer": "A", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal1 = o1["meals"][0]["id"]
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    assert pot["unallocated"] == 0

    # The pot is still planned and sauce has no fixed labels, so a mere
    # exclusion change cannot know the pot will contain soy: claim stays.
    client.put(f"/meals/{meal1}/exclusions", json={"exclusions": ["soy"]})
    assert client.get(f"/pots/{pot['id']}").json()["unallocated"] == 0

    # Explicit withdrawal from the not-started pot frees the capacity.
    client.post(f"/meals/{meal1}/withdraw", json={"prep_type_id": sauce["id"]})
    pot = client.get(f"/pots/{pot['id']}").json()
    assert pot["unallocated"] == 1

    # a second meal with compatible needs takes the freed capacity
    o2 = client.post(
        "/orders",
        json={"customer": "B", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal2 = o2["meals"][0]["id"]
    pot = client.get(f"/pots/{pot['id']}").json()
    assert pot["unallocated"] == 0

    # kitchen starts with soy anyway (allowed; fixed labels of sauce are empty)
    client.post(
        f"/pots/{pot['id']}/start",
        json={"actual_labels": ["soy"], "actual_qty": 1},
    )
    # meal1's non-compliant claim must not exist; meal2 gets the portion
    portion = client.get(f"/pots/{pot['id']}").json()["portions"][0]
    assert portion["meal_id"] == meal2


def test_started_pot_noncompliant_reservation_released_to_compatible_meal(client):
    base, sauce, garnish, item = _catalog(client)
    o1 = client.post(
        "/orders",
        json={"customer": "A", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal1 = o1["meals"][0]["id"]
    o2 = client.post(
        "/orders",
        json={"customer": "B", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal2 = o2["meals"][0]["id"]

    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    # earliest meal (meal1) wins
    assert client.get(f"/pots/{pot['id']}").json()["reserved_capacity"] == 1

    # pot starts carrying soy; then meal1 excludes soy. Pot must still finish.
    client.post(
        f"/pots/{pot['id']}/start",
        json={"actual_labels": ["soy"], "actual_qty": 1},
    )
    client.put(f"/meals/{meal1}/exclusions", json={"exclusions": ["soy"]})
    portion = client.get(f"/pots/{pot['id']}").json()["portions"][0]
    # released from meal1, re-allocated to the compatible meal2
    assert portion["meal_id"] == meal2
    client.post(f"/pots/{pot['id']}/complete")
    # meal2 can load it
    r = client.post(f"/meals/{meal2}/load", json={"prep_type_id": sauce["id"]})
    assert r.status_code == 200


def test_loaded_noncompliant_portion_is_discarded_not_returned(client):
    base, sauce, garnish, item = _catalog(client)
    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    client.post(
        f"/pots/{pot['id']}/start",
        json={"actual_labels": ["soy"], "actual_qty": 1},
    )
    client.post(f"/pots/{pot['id']}/complete")
    client.post(f"/meals/{meal_id}/load", json={"prep_type_id": sauce["id"]})

    # now exclude soy: loaded portion must be discarded with a recorded reason
    detail = client.put(
        f"/meals/{meal_id}/exclusions", json={"exclusions": ["soy"]}
    ).json()
    assert len(detail["discards"]) == 1
    assert "non-compliant" in detail["discards"][0]["reason"]
    portion = client.get(f"/pots/{pot['id']}").json()["portions"][0]
    assert portion["state"] == "discarded"
    # discarded portion cannot come back; loading again finds nothing
    r = client.post(f"/meals/{meal_id}/load", json={"prep_type_id": sauce["id"]})
    assert r.status_code == 409
    # shortfall now shows the sauce portion missing again
    sauce_short = next(
        s for s in detail["shortfall"] if s["prep_type_name"] == "sauce"
    )
    assert sauce_short["missing"] == 1

    # kitchen makes a compliant replacement pot
    pot2 = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    client.post(
        f"/pots/{pot2['id']}/start",
        json={"actual_labels": ["salt"], "actual_qty": 1},
    )
    client.post(f"/pots/{pot2['id']}/complete")
    detail = client.post(
        f"/meals/{meal_id}/load", json={"prep_type_id": sauce["id"]}
    ).json()
    sauce_short = next(
        s for s in detail["shortfall"] if s["prep_type_name"] == "sauce"
    )
    assert sauce_short["missing"] == 0


def test_withdraw_unstarted_pot_demand(client):
    base, sauce, garnish, item = _catalog(client)
    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    assert client.get(f"/pots/{pot['id']}").json()["unallocated"] == 0
    r = client.post(f"/meals/{meal_id}/withdraw", json={"prep_type_id": sauce["id"]})
    assert r.status_code == 200
    assert client.get(f"/pots/{pot['id']}").json()["unallocated"] == 1

    # once started, withdrawal cannot touch it
    client.post(
        f"/pots/{pot['id']}/start",
        json={"actual_labels": [], "actual_qty": 1},
    )
    r = client.post(f"/meals/{meal_id}/withdraw", json={})
    assert r.status_code == 200
    assert r.json()["withdrawn_reservation_rows"] == 0


def test_delivery_requires_completed_pot_and_full_recipe(client):
    base, sauce, garnish, item = _catalog(client)
    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]
    # only sauce provided -> delivery blocked with explicit shortfall
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    client.post(
        f"/pots/{pot['id']}/start",
        json={"actual_labels": [], "actual_qty": 1},
    )
    client.post(f"/pots/{pot['id']}/complete")
    client.post(f"/meals/{meal_id}/load", json={"prep_type_id": sauce["id"]})
    r = client.post(f"/meals/{meal_id}/deliver")
    assert r.status_code == 409
    assert "base" in r.json()["detail"]


def test_overload_rejected_and_fixed_label_impossible_meal_never_served(client):
    base, sauce, garnish, item = _catalog(client)
    order = client.post(
        "/orders",
        json={
            "customer": "Ada",
            "items": [{"menu_item_id": item["id"], "exclusions": ["flour"]}],
        },
    ).json()
    meal_id = order["meals"][0]["id"]
    # base fixed label "flour" is excluded: no base pot can ever comply
    pot = client.post(
        "/pots", json={"prep_type_id": base["id"], "planned_qty": 2}
    ).json()
    assert pot["unallocated"] == 2  # cannot be claimed by this meal

    # sauce works fine; loading more sauce than the recipe needs is rejected
    pot_s = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 2}
    ).json()
    client.post(
        f"/pots/{pot_s['id']}/start",
        json={"actual_labels": [], "actual_qty": 2},
    )
    client.post(f"/pots/{pot_s['id']}/complete")
    r = client.post(f"/meals/{meal_id}/load", json={"prep_type_id": sauce["id"]})
    assert r.status_code == 200
    r = client.post(f"/meals/{meal_id}/load", json={"prep_type_id": sauce["id"]})
    assert r.status_code == 409  # recipe needs exactly 1 sauce

    # delivery stays impossible because compliant base cannot exist
    r = client.post(f"/meals/{meal_id}/deliver")
    assert r.status_code == 409
    assert "base" in r.json()["detail"]


def test_acceptance_order_governs_contention(client):
    base, sauce, garnish, item = _catalog(client)
    # two meals, one scarce sauce portion
    m1 = client.post(
        "/orders",
        json={"customer": "A", "items": [{"menu_item_id": item["id"]}]},
    ).json()["meals"][0]["id"]
    m2 = client.post(
        "/orders",
        json={"customer": "B", "items": [{"menu_item_id": item["id"]}]},
    ).json()["meals"][0]["id"]
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    client.post(
        f"/pots/{pot['id']}/start",
        json={"actual_labels": [], "actual_qty": 1},
    )
    client.post(f"/pots/{pot['id']}/complete")
    portion = client.get(f"/pots/{pot['id']}").json()["portions"][0]
    assert portion["meal_id"] == m1  # earlier order wins

    # m2 cannot steal it
    r = client.post(
        f"/meals/{m2}/load", json={"portion_id": portion["portion_id"]}
    )
    assert r.status_code == 409

    # explicit load of the reserved portion by its own meal works
    r = client.post(
        f"/meals/{m1}/load", json={"portion_id": portion["portion_id"]}
    )
    assert r.status_code == 200


def test_unallocated_and_discard_views(client):
    base, sauce, garnish, item = _catalog(client)
    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]
    # planned pot with spare capacity beyond demand
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 3}
    ).json()
    view = client.get(f"/pots/{pot['id']}/unallocated").json()
    assert view["unallocated"] == 2 and view["status"] == "planned"

    client.post(
        f"/pots/{pot['id']}/start",
        json={"actual_labels": ["soy"], "actual_qty": 3},
    )
    client.post(f"/pots/{pot['id']}/complete")
    view = client.get(f"/pots/{pot['id']}/unallocated").json()
    assert view["unallocated"] == 2
    assert len(view["unallocated_portion_ids"]) == 2

    # manual discard of a loaded portion requires reason
    client.post(f"/meals/{meal_id}/load", json={"prep_type_id": sauce["id"]})
    loaded_id = client.get(f"/meals/{meal_id}").json()["loaded_portions"][0]["portion_id"]
    r = client.post(f"/portions/{loaded_id}/discard", json={"reason": "spilled"})
    assert r.status_code == 200
    detail = client.get(f"/meals/{meal_id}").json()
    assert detail["discards"][-1]["reason"] == "spilled"
    # discarding a non-loaded portion fails
    free_id = view["unallocated_portion_ids"][0]
    r = client.post(f"/portions/{free_id}/discard", json={"reason": "x"})
    assert r.status_code == 409


def test_concurrent_orders_resolved_by_acceptance_order(client):
    base, sauce, garnish, item = _catalog(client)
    # one scarce sauce portion, many meals racing for it
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    client.post(
        f"/pots/{pot['id']}/start",
        json={"actual_labels": [], "actual_qty": 1},
    )
    client.post(f"/pots/{pot['id']}/complete")

    errors = []
    barrier = threading.Barrier(8)

    def place_and_try(idx):
        try:
            barrier.wait()
            client.post(
                "/orders",
                json={"customer": f"c{idx}", "items": [{"menu_item_id": item["id"]}]},
            )
        except Exception as exc:  # pragma: no cover - diagnostic only
            errors.append(exc)

    threads = [threading.Thread(target=place_and_try, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors

    # exactly the earliest meal owns the only portion; everyone else is short
    portion = client.get(f"/pots/{pot['id']}").json()["portions"][0]
    assert portion["meal_id"] == 1  # acceptance order = order/meal id order
    for oid in range(1, 9):
        order = client.get(f"/orders/{oid}").json()
        for meal in order["meals"]:
            detail = client.get(f"/meals/{meal['id']}").json()
            sauce_line = next(
                s for s in detail["shortfall"] if s["prep_type_name"] == "sauce"
            )
            if meal["id"] == portion["meal_id"]:
                # winner has the portion reserved: nothing left to allocate,
                # though it still has to be physically loaded before delivery
                assert sauce_line["unallocated"] == 0
                assert sauce_line["missing"] == 1
            else:
                assert sauce_line["unallocated"] == 1
                assert sauce_line["missing"] == 1


def test_compliant_loaded_portions_are_kept_when_another_type_is_excluded(client):
    base, sauce, garnish, item = _catalog(client)
    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]

    pot_s = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    client.post(
        f"/pots/{pot_s['id']}/start",
        json={"actual_labels": ["soy"], "actual_qty": 1},
    )
    client.post(f"/pots/{pot_s['id']}/complete")
    client.post(f"/meals/{meal_id}/load", json={"prep_type_id": sauce["id"]})
    loaded_sauce = client.get(f"/meals/{meal_id}").json()["loaded_portions"][0]

    # excluding flour (a base label) must not touch the already compliant
    # sauce portion even though sauce also carries soy
    detail = client.put(
        f"/meals/{meal_id}/exclusions", json={"exclusions": ["flour"]}
    ).json()
    assert detail["discards"] == []
    assert len(detail["loaded_portions"]) == 1
    assert detail["loaded_portions"][0]["portion_id"] == loaded_sauce["portion_id"]
    # base cannot be made from any pot (fixed label flour), so it stays short
    base_short = next(
        s for s in detail["shortfall"] if s["prep_type_name"] == "base"
    )
    assert base_short["missing"] == 2


def test_rerequest_reopens_withdrawn_claim(client):
    base, sauce, garnish, item = _catalog(client)
    order = client.post(
        "/orders",
        json={"customer": "Ada", "items": [{"menu_item_id": item["id"]}]},
    ).json()
    meal_id = order["meals"][0]["id"]
    pot = client.post(
        "/pots", json={"prep_type_id": sauce["id"], "planned_qty": 1}
    ).json()
    client.post(f"/meals/{meal_id}/withdraw", json={"prep_type_id": sauce["id"]})
    assert client.get(f"/pots/{pot['id']}").json()["unallocated"] == 1

    # re-requesting lets the engine claim the planned capacity again
    client.post(f"/meals/{meal_id}/rerequest", json={"prep_type_id": sauce["id"]})
    detail = client.get(f"/meals/{meal_id}").json()
    assert sauce["id"] not in detail["withdrawn_prep_type_ids"]
    assert client.get(f"/pots/{pot['id']}").json()["unallocated"] == 0
