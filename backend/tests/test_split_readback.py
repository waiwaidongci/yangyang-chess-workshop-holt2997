"""Per-week readback: split headcounts, backtest bounds and sign-off basis."""
import pytest

from tests.conftest import requires_db
from tests.test_split_api import (
    _create_plan, _rows, _seed_classes, _seed_run, _sign, _token,
)
from uuid import uuid4

pytestmark = requires_db


@pytest.fixture(scope="module")
def seeded(database):
    from src.models import users
    from src.security import password_digest

    rows = _rows()
    with database.connection() as conn:
        for role in ("analyst", "reviewer", "reader"):
            if users.by_username(conn, role) is None:
                users.insert(conn, role, role, password_digest("Local-chess-2026!"))
        run_id, _ = _seed_run(conn, rows, name=f"readback-combined-{uuid4()}.csv")
        classes = _seed_classes(conn, rows)
    client = _client()
    yield client, run_id, classes, rows
    client.close()


def _client():
    from fastapi.testclient import TestClient

    from src.app import app

    return TestClient(app)


def test_week_readback_reports_headcounts_bounds_and_receipts(seeded):
    client, run_id, classes, _ = seeded
    plan = _create_plan(client, run_id, classes)
    beginner = _sign(client, plan["id"], "beginner")

    view = client.get(f"/api/split-plans/{plan['id']}/weeks", headers=_token(client, "reader"))
    assert view.status_code == 200, view.text
    body = view.json()

    assert body["plan_id"] == plan["id"]
    assert body["state"] == "active"
    assert len(body["weeks"]) == 6
    assert body["adjust_order"]

    for position, week in enumerate(body["weeks"]):
        for key in ("beginner", "advanced"):
            entry = week["classes"][key]
            # Headcount, backtest envelope and dataset lineage are all present.
            assert entry["headcount"] is not None
            assert entry["low"] <= entry["headcount"] <= entry["high"]
            assert entry["error_low"] <= entry["error_high"]
            assert entry["backtest_mae"] >= 0
            assert len(entry["dataset_sha256"]) == 64
            assert entry["source"] in {"reconciled", "signed"}
        assert week["classes"]["beginner"]["headcount"] + \
            week["classes"]["advanced"]["headcount"] == week["total_headcount"]
        # Beginner signed, so every week points at the same receipt.
        assert week["classes"]["beginner"]["signed"] is True
        assert week["classes"]["beginner"]["signoff_id"] == beginner["id"]
        assert week["classes"]["advanced"]["signed"] is False
        assert week["classes"]["advanced"]["signoff_id"] is None

    receipts = {item["class_key"]: item for item in body["signoffs"]}
    assert receipts["beginner"]["headcounts"] == beginner["headcounts"]
    assert receipts["beginner"]["receipt"]["headcounts"] == beginner["headcounts"]


def test_week_readback_carries_the_signed_numbers_into_a_new_version(seeded):
    client, run_id, classes, _ = seeded
    first = _create_plan(client, run_id, classes)
    beginner = _sign(client, first["id"], "beginner")
    second = _create_plan(client, run_id, classes, chain_id=first["chain_id"])

    view = client.get(f"/api/split-plans/{second['id']}/weeks", headers=_token(client, "reader")).json()
    assert view["version"] == 2
    for position, week in enumerate(view["weeks"]):
        assert week["classes"]["beginner"]["source"] == "signed"
        assert week["classes"]["beginner"]["headcount"] == beginner["headcounts"][position]
        # The same chain-level receipt backs the carried numbers on version 2.
        assert week["classes"]["beginner"]["signoff_id"] == beginner["id"]
        assert week["classes"]["beginner"]["signoff_version"] == 1
        assert week["classes"]["advanced"]["source"] == "reconciled"

    receipts = {item["class_key"]: item for item in view["signoffs"]}
    assert receipts["beginner"]["id"] == beginner["id"]
    assert receipts["beginner"]["headcounts"] == beginner["headcounts"]


def test_week_readback_requires_auth_and_reports_missing(seeded):
    client, run_id, classes, _ = seeded
    plan = _create_plan(client, run_id, classes)
    assert client.get(f"/api/split-plans/{plan['id']}/weeks").status_code == 401
    missing = client.get(f"/api/split-plans/{uuid4()}/weeks", headers=_token(client, "reader"))
    assert missing.status_code == 404 and missing.json()["code"] == "plan_missing"
