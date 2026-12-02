from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query

from src.cache import write_allowed
from src.enums import Role
from src.errors import Problem
from src.principal import current_user, require
from src.schemas.split import PlanDetail, PlanInput, PlanItem, SignoffInput
from src.services import split


router = APIRouter(prefix="/split-plans", tags=["Two-class split handoff"])


@router.post("", response_model=PlanDetail, status_code=201)
def create_plan(
    data: PlanInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require(Role.ANALYST)),
):
    if not write_allowed(f"split-plan:{user['id']}", 20):
        raise Problem(429, "split_plan_limited", "Split plan quota reached.")
    return split.create_plan(data, user["id"], key)


@router.get("", response_model=list[PlanItem])
def list_plans(
    chain_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    offset: Annotated[int, Query(ge=0)] = 0,
    _user=Depends(current_user),
):
    return split.list_plans(chain_id, limit, offset)


@router.get("/{plan_id}", response_model=PlanDetail)
def plan_detail(plan_id: UUID, _user=Depends(current_user)):
    return split.read_plan(plan_id)


@router.get("/{plan_id}/weeks")
def week_readback(plan_id: UUID, _user=Depends(current_user)):
    """Read back per-week split headcounts, backtest envelope and receipts."""
    return split.read_weeks(plan_id)


@router.post("/{plan_id}/signoffs", status_code=201)
def sign(
    plan_id: UUID,
    data: SignoffInput,
    key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=1, max_length=96)] = None,
    user=Depends(require(Role.REVIEWER)),
):
    if not write_allowed(f"split-sign:{user['id']}", 30):
        raise Problem(429, "split_sign_limited", "Sign-off quota reached.")
    return split.sign(plan_id, data, user["id"], key)
