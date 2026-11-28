"""Pydantic request models."""
from __future__ import annotations

from pydantic import BaseModel, Field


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
