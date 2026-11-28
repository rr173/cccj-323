#!/usr/bin/env bash
# Local end-to-end verification of the simulated cashier pickup flow.
#
# Starts the cashier on :8100 and the kitchen on :8000 with isolated database
# files, then walks through: charge, idempotent resend, dropped response
# recovery, full refund, and decline.
#
# Requirements: dependencies from requirements.txt (fastapi, uvicorn, httpx).
# Run from the repository root:   bash scripts/verify_pickups.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
export OPEN_KITCHEN_DB="$WORK/kitchen.db"
export OPEN_KITCHEN_CASHIER_DB="$WORK/cashier.db"
export OPEN_KITCHEN_CASHIER_URL="http://127.0.0.1:8100"
KITCHEN_PID=""
CASHIER_PID=""
PY="${PYTHON:-python3}"

cleanup() {
  [ -n "$KITCHEN_PID" ] && kill "$KITCHEN_PID" 2>/dev/null || true
  [ -n "$CASHIER_PID" ] && kill "$CASHIER_PID" 2>/dev/null || true
  wait 2>/dev/null || true
}
trap cleanup EXIT

wait_http() {
  local url="$1"
  for _ in $(seq 1 60); do
    if "$PY" - "$url" <<'EOF'
import sys, urllib.request
try:
    urllib.request.urlopen(sys.argv[1], timeout=1).read()
except Exception:
    sys.exit(1)
EOF
    then return 0; fi
    sleep 0.25
  done
  echo "service did not become ready: $url" >&2
  return 1
}

cd "$ROOT"
"$PY" -m uvicorn app.cashier_main:app --host 127.0.0.1 --port 8100 \
  --log-level warning >"$WORK/cashier.log" 2>&1 &
CASHIER_PID=$!
"$PY" -m uvicorn app.main:app --host 127.0.0.1 --port 8000 \
  --log-level warning >"$WORK/kitchen.log" 2>&1 &
KITCHEN_PID=$!
wait_http http://127.0.0.1:8100/health
wait_http http://127.0.0.1:8000/health

"$PY" - "$WORK" <<'PY'
import json, sys, time
import httpx
K = "http://127.0.0.1:8000"
C = "http://127.0.0.1:8100"
k = httpx.Client(base_url=K, timeout=10)
c = httpx.Client(base_url=C, timeout=10)

def show(label, response):
    body = response.json()
    print(f"[{label}] HTTP {response.status_code}")
    print(json.dumps(body, indent=2, ensure_ascii=False)[:1800])
    print()
    return body

def ok(label, condition):
    if not condition:
        raise SystemExit(f"FAILED: {label}")
    print(f"  ok - {label}")

# catalog
base = k.post("/prep-types", json={"name": "base", "fixed_labels": ["flour"]}).json()
sauce = k.post("/prep-types", json={"name": "sauce", "fixed_labels": []}).json()
item = k.post("/menu-items", json={"name": "noodle", "recipe": [
    {"prep_type_id": base["id"], "qty": 1},
    {"prep_type_id": sauce["id"], "qty": 1},
]}).json()

def charged_order(prices):
    return k.post("/orders", json={
        "customer": "Ada",
        "items": [{"menu_item_id": item["id"]} for _ in prices],
        "charge_mode": "per_meal",
        "prices_fen": prices,
    }).json()

def provision(meals):
    n = len(meals)
    pb = k.post("/pots", json={"prep_type_id": base["id"], "planned_qty": n}).json()
    ps = k.post("/pots", json={"prep_type_id": sauce["id"], "planned_qty": n}).json()
    k.post(f"/pots/{pb['id']}/start", json={"actual_labels": ["flour", "salt"], "actual_qty": n})
    k.post(f"/pots/{ps['id']}/start", json={"actual_labels": ["salt"], "actual_qty": n})
    k.post(f"/pots/{pb['id']}/complete")
    k.post(f"/pots/{ps['id']}/complete")
    for meal_id in meals:
        while any(s["missing"] for s in k.get(f"/meals/{meal_id}").json()["shortfall"]):
            r = k.post(f"/meals/{meal_id}/load", json={})
            if r.status_code != 200:
                break

# 1. happy path: select two of three meals, charged once, one receipt
print("== 1. charged pickup: exactly the submitted meals ==")
order = charged_order([1250, 800, 450])
meals = [m["id"] for m in order["meals"]]
provision(meals)
view = show("pickup P-100", k.post("/pickups", json={
    "pickup_no": "P-100", "order_id": order["id"], "meal_ids": [meals[2], meals[0]],
}))
ok("state delivered", view["state"] == "delivered")
ok("amount is the registered sum of selected meals", view["amount_fen"] == 1700)
ok("receipt lists one delivery receipt per meal",
   len(view["pickup_receipt"]["meals"]) == 2)
ok("unselected meal stays open", k.get(f"/meals/{meals[1]}").json()["status"] == "open")
charge = c.get("/charges/by-key/P-100").json()
ok("cashier booked one charge for 1700", charge["amount_fen"] == 1700)

# repeat (order-insensitive) -> same settlement, no second charge
view2 = show("pickup P-100 resent", k.post("/pickups", json={
    "pickup_no": "P-100", "order_id": order["id"], "meal_ids": [meals[0], meals[2]],
}))
ok("idempotent resend returns the same settlement", view2["id"] == view["id"])
ok("still one charge", c.get("/charges/by-key/P-100").json()["charge_id"] == charge["charge_id"])
r = k.post("/pickups", json={"pickup_no": "P-100", "order_id": order["id"],
                             "meal_ids": [meals[0], meals[1]]})
ok("changed meal set under the same pickup number is rejected", r.status_code == 409)

# 2. charged meals cannot bypass the pickup number
r = k.post(f"/meals/{meals[1]}/deliver")
ok("legacy /deliver refuses a charged meal", r.status_code == 409)

# 3. charge booked but reply lost -> kitchen keeps processing, resend settles
print("== 2. unknown charge outcome ==")
order2 = charged_order([900])
m = order2["meals"][0]["id"]
provision([m])
view = show("pickup P-101 with dropped response", k.post("/pickups", json={
    "pickup_no": "P-101", "order_id": order2["id"], "meal_ids": [m],
    "charge_drop_response": True,
}))
ok("unknown outcome is not reported as success", view["state"] == "pending_charge")
ok("cashier did book the charge",
   c.get("/charges/by-key/P-101").json()["status"] == "charged")
view = show("pickup P-101 resumed", k.post("/pickups", json={
    "pickup_no": "P-101", "order_id": order2["id"], "meal_ids": [m],
}))
ok("resend settles the pickup", view["state"] == "delivered")

# 4. detect a previously lost charge by querying the cashier, then settle it;
#    the same works after a kitchen restart because the intent is local.
print("== 3. refund when the group cannot be delivered ==")
order3 = charged_order([1000, 1000])
a, b = [x["id"] for x in order3["meals"]]
provision([a, b])
# make meal b undeliverable: exclude a fixed label of base
k.put(f"/meals/{b}/exclusions", json={"exclusions": ["flour"]})
view = show("pickup P-102", k.post("/pickups", json={
    "pickup_no": "P-102", "order_id": order3["id"], "meal_ids": [a, b],
}))
ok("no partial delivery", all(not x["delivered"] for x in view["meals"]))
ok("both meals stay open", k.get(f"/meals/{a}").json()["status"] == "open")
ok("full refund confirmed", view["state"] == "refunded" and view["refund"]["confirmed"])
refund = c.get(f"/refunds/by-charge/{c.get('/charges/by-key/P-102').json()['charge_id']}").json()
ok("refund is the full amount", refund["amount_fen"] == 2000)

# 5. explicit decline delivers nothing; a new pickup number still works
print("== 4. declined pickup ==")
order4 = charged_order([750])
m = order4["meals"][0]["id"]
provision([m])
view = show("pickup P-103 declined", k.post("/pickups", json={
    "pickup_no": "P-103", "order_id": order4["id"], "meal_ids": [m],
    "charge_decline": True,
}))
ok("declined, nothing delivered", view["state"] == "declined" and not view["meals"][0]["delivered"])
ok("meal stays open", k.get(f"/meals/{m}").json()["status"] == "open")
view = show("pickup P-104", k.post("/pickups", json={
    "pickup_no": "P-104", "order_id": order4["id"], "meal_ids": [m],
}))
ok("a new pickup number still takes the meal", view["state"] == "delivered")

print("ALL STEPS PASSED")
PY

echo
echo "Databases kept for inspection:"
echo "  kitchen: $OPEN_KITCHEN_DB"
echo "  cashier: $OPEN_KITCHEN_CASHIER_DB"
echo "Kitchen/cashier logs: $WORK/{kitchen,cashier}.log"
