"""Pydantic request models."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, StrictInt


class PrepTypeIn(BaseModel):
    name: str = Field(min_length=1)
    fixed_labels: list[str] = Field(default_factory=list)


class RecipeLineIn(BaseModel):
    prep_type_id: int
    qty: int = Field(gt=0)


class MenuItemIn(BaseModel):
    name: str = Field(min_length=1)
    description: str = ""
    recipe: list[RecipeLineIn]


class OrderItemIn(BaseModel):
    menu_item_id: int
    exclusions: list[str] = Field(default_factory=list)


class OrderIn(BaseModel):
    customer: str = Field(min_length=1)
    items: list[OrderItemIn]
    # Charging is opt-in. Without a mode the order keeps the legacy unpaid
    # delivery endpoints.
    charge_mode: Literal["per_meal"] | None = None
    # Exactly one immutable positive-integer price in fen (分) per meal,
    # positionally aligned with ``items``. Strict ints: booleans / floats /
    # numeric strings are rejected.
    prices_fen: list[StrictInt] | None = None


class ExclusionsIn(BaseModel):
    exclusions: list[str]


class PotPlanIn(BaseModel):
    prep_type_id: int
    planned_qty: int = Field(gt=0)


class BatchUseIn(BaseModel):
    batch_id: int
    qty: int = Field(gt=0)


class PortionUseIn(BaseModel):
    portion_id: int


class PotStartIn(BaseModel):
    actual_labels: list[str] = Field(default_factory=list)
    actual_qty: int = Field(gt=0)
    # Actual material declaration at start. Optional for backwards
    # compatibility: a start without any declaration keeps unregistered
    # provenance (来源未登记).
    batch_inputs: list[BatchUseIn] = Field(default_factory=list)
    portion_inputs: list[PortionUseIn] = Field(default_factory=list)


class LoadIn(BaseModel):
    portion_id: int | None = None
    prep_type_id: int | None = None


class DiscardIn(BaseModel):
    reason: str = Field(min_length=1)


class WithdrawIn(BaseModel):
    prep_type_id: int | None = None


class BatchIn(BaseModel):
    batch_no: str = Field(min_length=1)
    qty_received: int = Field(gt=0)


class PickupIn(BaseModel):
    """Submit a set of meal numbers under one pickup number for one sticky
    charged order. Order of ``meal_ids`` is irrelevant."""

    pickup_no: str = Field(min_length=1)
    order_id: StrictInt
    meal_ids: list[StrictInt]
    # Local simulation hooks (no real payment). They let the caller reproduce
    # every "outcome unknown" interleaving deliberately.
    charge_decline: bool = False
    decline_reason: str | None = None
    charge_drop_response: bool = False
    charge_delay_seconds: float = Field(default=0, ge=0, le=30)
    refund_drop_response: bool = False
    refund_delay_seconds: float = Field(default=0, ge=0, le=30)

    def simulation(self) -> dict:
        return {
            "charge_decline": self.charge_decline,
            "decline_reason": self.decline_reason,
            "charge_drop_response": self.charge_drop_response,
            "charge_delay_seconds": self.charge_delay_seconds,
            "refund_drop_response": self.refund_drop_response,
            "refund_delay_seconds": self.refund_delay_seconds,
        }
