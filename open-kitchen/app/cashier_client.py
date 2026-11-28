"""Simulated cashier client (local, no real payment).

The cashier is a separate process with its own persistent SQLite file. It
supports exactly:

* idempotent charge by pickup number (``POST /charges``),
* lookup of a charge / refund (``GET /charges/{id}``, ``GET /refunds/{id}``),
* full refund in the original channel only (``POST /refunds``).

Failure simulation is part of the *request*, not a global switch, so tests
and local verification can reproduce every interleaving without restarting
anything:

* ``simulate.decline``   -> the charge is explicitly refused, nothing booked;
* ``simulate.drop_response`` -> the charge/refund is booked, then the HTTP
  response is lost (client sees a transport error, the cashier record
  remains). The kitchen must never treat that as success or as a refund.
"""
from __future__ import annotations

import os
import uuid
from typing import Any

import httpx


class CashierUnavailable(Exception):
    """No HTTP response arrived: outcome is unknown, keep the intent."""


class CashierRejected(Exception):
    """The cashier answered with an explicit refusal (or a 4xx)."""

    def __init__(self, detail: str, *, status_code: int = 409):
        self.detail = detail
        self.status_code = status_code
        super().__init__(detail)


def _cashier_base_url() -> str:
    return os.environ.get("OPEN_KITCHEN_CASHIER_URL", "http://127.0.0.1:8100").rstrip("/")


def _timeout() -> float:
    return float(os.environ.get("OPEN_KITCHEN_CASHIER_TIMEOUT", "5"))


class CashierClient:
    """Thin HTTP client. One short-lived request per call; no retries here."""

    def __init__(self, base_url: str | None = None, transport: httpx.BaseTransport | None = None):
        self.base_url = base_url or _cashier_base_url()
        self._transport = transport

    def _request(self, method: str, path: str, **kwargs) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            with httpx.Client(
                timeout=_timeout(), transport=self._transport
            ) as client:
                response = client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:  # connection refused, timeout, reset ...
            raise CashierUnavailable(str(exc)) from exc
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail", response.text)
            except Exception:  # pragma: no cover - non-JSON error body
                detail = response.text
            # 4xx are definite answers (explicit refusal / bad request).
            if 400 <= response.status_code < 500:
                raise CashierRejected(str(detail), status_code=409)
            raise CashierUnavailable(
                f"cashier returned HTTP {response.status_code}: {detail}"
            )
        try:
            return response.json()
        except Exception as exc:  # pragma: no cover - malformed response
            raise CashierUnavailable("cashier returned a malformed body") from exc

    def charge(
        self,
        *,
        idempotency_key: str,
        pickup_no: str,
        order_id: int,
        meal_ids: list[int],
        amount_fen: int,
        simulate: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Idempotent charge by pickup number. Unknown outcome on transport error."""
        return self._request(
            "POST",
            "/charges",
            json={
                "idempotency_key": idempotency_key,
                "pickup_no": pickup_no,
                "order_id": order_id,
                "meal_ids": sorted(meal_ids),
                "amount_fen": amount_fen,
                "simulate": simulate or {},
            },
        )

    def get_charge(self, charge_id: int | str) -> dict[str, Any]:
        return self._request("GET", f"/charges/{charge_id}")

    def get_charge_by_key(self, idempotency_key: str) -> dict[str, Any]:
        return self._request("GET", f"/charges/by-key/{idempotency_key}")

    def refund(
        self,
        *,
        charge_id: int | str,
        idempotency_key: str,
        simulate: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Full refund, original channel only. Idempotent by charge id."""
        try:
            charge_id_int = int(charge_id)
        except (TypeError, ValueError) as exc:
            raise CashierRejected(f"invalid charge reference {charge_id!r}") from exc
        return self._request(
            "POST",
            "/refunds",
            json={
                "charge_id": charge_id_int,
                "idempotency_key": idempotency_key,
                "simulate": simulate or {},
            },
        )

    def get_refund(self, refund_id: int | str) -> dict[str, Any]:
        return self._request("GET", f"/refunds/{refund_id}")

    def get_refund_by_charge(self, charge_id: int | str) -> dict[str, Any]:
        return self._request("GET", f"/refunds/by-charge/{charge_id}")


def new_charge_request_id(pickup_no: str) -> str:
    """Stable per-pickup idempotency key used by the kitchen."""
    return f"kitchen-pickup-{pickup_no}"


def new_refund_request_id(pickup_no: str) -> str:
    return f"kitchen-refund-{pickup_no}"


def mint_cashier_key(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"
