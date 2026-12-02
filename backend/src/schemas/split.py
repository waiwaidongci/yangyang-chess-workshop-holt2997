from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.domain.split import CLASSES


class ClassDataset(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    dataset_id: UUID
    class_key: Literal["beginner", "advanced"]


class PlanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    run_id: UUID
    classes: list[ClassDataset] = Field(min_length=1, max_length=2)
    chain_id: UUID | None = None

    @model_validator(mode="after")
    def distinct_classes(self):
        keys = [entry.class_key for entry in self.classes]
        if len(set(keys)) != len(keys):
            raise ValueError("Each class may appear only once.")
        if set(keys) != set(CLASSES):
            raise ValueError("Both the beginner and advanced classes are required.")
        return self


class SignoffInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    class_key: Literal["beginner", "advanced"]
    confirm: bool = True


class WeekItem(BaseModel):
    slot: int
    total_headcount: int
    reconcile: dict[str, Any]
    classes: dict[str, Any]


class PlanItem(BaseModel):
    id: UUID
    chain_id: UUID
    version: int
    run_id: UUID
    dataset_id: UUID
    state: str
    class_datasets: dict[str, Any]
    forecast_slots: list[int]
    created_at: datetime


class PlanDetail(PlanItem):
    gate: dict[str, Any]
    basis: dict[str, Any]
    weeks: list[WeekItem]
    paused_slots: list[int]
    signoffs: list[dict[str, Any]]
