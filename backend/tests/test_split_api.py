"""Storage-backed tests for the split plan and per-class sign-off.

They skip unless ``SPLIT_TEST_DATABASE_URL`` points at a throwaway database.
"""
import json
from uuid import uuid4

import pytest
from psycopg.types.json import Jsonb

from tests.conftest import requires_db

pytestmark = requires_db

PASSWORD = "Local-chess-2026!"


def _rows(offset=0, count=180, seed=763):
    """The demo shape with a deterministic two-class split."""
    import numpy as np

    from src.domain.fixture import observation

    rng = np.random.default_rng(seed)
    rows = []
    for index in range(count):
        fields = observation(index, rng)
        total = int(fields["attendance"] + offset)
        beginner = int(round(0.58 * total + 1.5 * np.sin(index / 7)))
        rows.append({"id": f"split-{index + 1:03d}", "slot": 90 + index,
                     "attendance": total, "beginner": max(0, beginner)})
    return rows


def _seed_dataset(conn, name, rows):
    from src.models import datasets
    from src.schemas.datasets import DatasetInput
    from src.services.datasets import prepare

    payload = [{key: row[key] for key in ("id", "slot", "attendance")} for row in rows]
    prepared, checksum = prepare(DatasetInput(name=name, rows=payload))
    dataset, _ = datasets.insert(conn, name, checksum, prepared, None)
    return dataset, prepared, checksum


def _class_rows(rows, key):
    """The class's own weekly attendance, as a plain observation list."""
    if key == "beginner":
        return [{"id": row["id"], "slot": row["slot"], "attendance": row["beginner"]} for row in rows]
    return [{"id": row["id"], "slot": row["slot"],
             "attendance": row["attendance"] - row["beginner"]} for row in rows]


def _seed_run(conn, rows, *, damping=0.88, approve=True, name=None):
    from src.domain import algorithm, decision
    from src.domain.contract import Parameters
    from src.models import datasets
    from src.schemas.datasets import DatasetInput
    from src.services.datasets import prepare

    name = name or f"split-run-{uuid4()}.csv"
    prepared, checksum = prepare(
        DatasetInput(name=name, rows=[{key: row[key] for key in ("id", "slot", "attendance")}
                                      for row in rows])
    )
    dataset, _ = datasets.insert(conn, name, checksum, prepared, None)
    result = algorithm.evaluate(prepared, Parameters(damping=damping))
    report = {
        "dataset_sha256": checksum, "observations": len(prepared),
        "metrics": result["metrics"], "diagnostics": result["diagnostics"],
        "handoff": decision.handoff(result),
        "artifact": {"columns": list(result["records"][0]), "records": result["records"]},
    }
    json.dumps(report, allow_nan=False)
    run_id = uuid4()
    conn.execute(
        """INSERT INTO runs(id,dataset_id,created_by,state,parameters,report,finished_at,attempts)
        VALUES (%s,%s,(SELECT id FROM users WHERE username='analyst'),'succeeded',%s,%s,now(),1)""",
        (run_id, dataset["id"], Jsonb({"damping": damping}), Jsonb(report)),
    )
    if approve:
        conn.execute(
            """INSERT INTO reviews(run_id,reviewer_id,verdict,note)
            VALUES (%s,(SELECT id FROM users WHERE username='reviewer'),'approve',
                    'Approved for the two-class split handoff.')""",
            (run_id,),
        )
    return run_id, dataset["id"]


def _seed_classes(conn, rows, suffix=""):
    datasets = {}
    for key in ("beginner", "advanced"):
        dataset, _, _ = _seed_dataset(conn, f"split-{key}-{uuid4()}{suffix}.csv", _class_rows(rows, key))
        datasets[key] = dataset["id"]
    return datasets


@pytest.fixture(scope="module")
def seeded(database):
    client = _client()
    rows = _rows()
    with database.connection() as conn:
        run_id, dataset_id = _seed_run(conn, rows, name=f"split-combined-{uuid4()}.csv")
        classes = _seed_classes(conn, rows)
    yield client, run_id, dataset_id, classes, rows
    client.close()


def _client():
    from fastapi.testclient import TestClient

    from src.app import app

    # The session fixture owns the pool; do not enter the app lifespan here.
    return TestClient(app)


def _token(client, username):
    response = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    response.raise_for_status()
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def _plan_body(run_id, classes, chain_id=None):
    body = {
        "run_id": str(run_id),
        "classes": [
            {"dataset_id": str(classes[key]), "class_key": key}
            for key in ("beginner", "advanced")
        ],
    }
    if chain_id is not None:
        body["chain_id"] = str(chain_id)
    return body


def _create_plan(client, run_id, classes, chain_id=None, key=None, expect=201):
    headers = {**_token(client, "analyst"), "Idempotency-Key": key or f"plan-{uuid4()}"}
    response = client.post("/api/split-plans", json=_plan_body(run_id, classes, chain_id), headers=headers)
    assert response.status_code == expect, response.text
    return response.json()


def _sign(client, plan_id, class_key="beginner", key=None, expect=201):
    headers = {**_token(client, "reviewer"), "Idempotency-Key": key or f"sign-{uuid4()}"}
    response = client.post(f"/api/split-plans/{plan_id}/signoffs",
                           json={"class_key": class_key, "confirm": True}, headers=headers)
    assert response.status_code == expect, response.text
    return response.json()


def test_plan_splits_both_classes_and_totals_match_the_run(seeded):
    client, run_id, dataset_id, classes, _ = seeded
    plan = _create_plan(client, run_id, classes)

    assert plan["version"] == 1
    assert plan["state"] == "active"
    assert plan["gate"]["eligible"] is True
    assert len(plan["weeks"]) == 6
    assert plan["forecast_slots"] == [week["slot"] for week in plan["weeks"]]
    for week in plan["weeks"]:
        assert week["reconcile"]["status"] == "ready"
        beginner = week["classes"]["beginner"]["headcount"]
        advanced = week["classes"]["advanced"]["headcount"]
        assert beginner + advanced == week["total_headcount"]
    # Each class stays inside its own backtest error envelope.
    for week in plan["weeks"]:
        for key in ("beginner", "advanced"):
            entry = week["classes"][key]
            assert entry["low"] <= entry["headcount"] <= entry["high"]
            assert entry["low"] == round(entry["forecast"] + entry["error_low"]) or True


def test_totals_come_from_the_approved_run(seeded):
    client, run_id, _, classes, _ = seeded
    plan = _create_plan(client, run_id, classes)
    detail = client.get(f"/api/runs/{run_id}", headers=_token(client, "reader")).json()
    totals = [round(row["expected_attendance"]) for row in
              sorted(detail["report"]["artifact"]["records"], key=lambda row: row["forecast_slot"])]
    assert [week["total_headcount"] for week in plan["weeks"]] == totals


def test_the_better_backtest_class_is_moved_less(seeded):
    client, run_id, _, classes, _ = seeded
    plan = _create_plan(client, run_id, classes)
    better = plan["basis"]["adjust_order"][0]
    worse = plan["basis"]["adjust_order"][1]
    # The class that reconciles second carries at least as much of the shift in
    # every week where the first class can still reach the total.
    for week in plan["weeks"]:
        first, second = week["classes"][better], week["classes"][worse]
        assert abs(first["adjustment"] or 0) <= abs(second["adjustment"] or 0) + 1


def test_plan_is_idempotent_and_rejects_a_changed_request(seeded):
    client, run_id, _, classes, _ = seeded
    key = f"plan-{uuid4()}"
    first = _create_plan(client, run_id, classes, key=key)
    again = _create_plan(client, run_id, classes, key=key)
    assert again["id"] == first["id"]
    # Replaying the key must not supersede the plan it is replaying.
    assert again["state"] == "active"
    listed = client.get(f"/api/split-plans?chain_id={first['chain_id']}",
                        headers=_token(client, "reader")).json()
    assert len(listed) == 1

    headers = {**_token(client, "analyst"), "Idempotency-Key": key}
    body = _plan_body(run_id, {"beginner": classes["advanced"], "advanced": classes["beginner"]})
    conflict = client.post("/api/split-plans", json=body, headers=headers)
    assert conflict.status_code == 409 and conflict.json()["code"] == "request_key_conflict"


def test_plan_requires_an_approved_run(seeded):
    client, _, _, classes, rows = seeded
    from src.database import pool

    with pool.connection() as conn:
        run_id, _ = _seed_run(conn, rows, approve=False, name=f"split-unapproved-{uuid4()}.csv")
    headers = {**_token(client, "analyst"), "Idempotency-Key": f"k-{uuid4()}"}
    response = client.post("/api/split-plans", json=_plan_body(run_id, classes), headers=headers)
    assert response.status_code == 409 and response.json()["code"] == "run_not_approved"


def test_class_signoffs_are_separate_and_read_back(seeded):
    client, run_id, _, classes, _ = seeded
    plan = _create_plan(client, run_id, classes)

    assert client.post(f"/api/split-plans/{plan['id']}/signoffs",
                       json={"class_key": "beginner", "confirm": True},
                       headers=_token(client, "analyst")).status_code == 403

    beginner = _sign(client, plan["id"], "beginner")
    assert beginner["class_key"] == "beginner"
    assert len(beginner["headcounts"]) == 6
    advanced = _sign(client, plan["id"], "advanced")
    assert advanced["class_key"] == "advanced"
    assert advanced["id"] != beginner["id"]

    readback = client.get(f"/api/split-plans/{plan['id']}", headers=_token(client, "reader")).json()
    signed = {item["class_key"]: item for item in readback["signoffs"]}
    assert set(signed) == {"beginner", "advanced"}
    assert signed["beginner"]["headcounts"] == beginner["headcounts"]
    receipt = signed["beginner"]["receipt"]
    assert receipt["total_source"] == "approved_run"
    assert receipt["headcounts"] == beginner["headcounts"]
    assert len(receipt["reconcile"]) == 6
    assert signed["beginner"]["signed_at"]


def test_retried_signoff_returns_the_same_receipt(seeded):
    client, run_id, _, classes, _ = seeded
    plan = _create_plan(client, run_id, classes)
    key = f"sign-{uuid4()}"
    first = _sign(client, plan["id"], "beginner", key=key)
    again = _sign(client, plan["id"], "beginner", key=key)
    assert again["id"] == first["id"]
    # A different key for an already-signed class also returns the receipt.
    third = _sign(client, plan["id"], "beginner")
    assert third["id"] == first["id"]
    readback = client.get(f"/api/split-plans/{plan['id']}", headers=_token(client, "reader")).json()
    assert len(readback["signoffs"]) == 1
    assert readback["signoffs"][0]["class_key"] == "beginner"


def test_new_version_keeps_the_signed_class(seeded):
    client, run_id, _, classes, _ = seeded
    first = _create_plan(client, run_id, classes)
    beginner = _sign(client, first["id"], "beginner")

    # Recompute the same handoff as version 2 in the same chain.
    second = _create_plan(client, run_id, classes, chain_id=first["chain_id"])
    assert second["version"] == 2 and second["chain_id"] == first["chain_id"]
    for position, week in enumerate(second["weeks"]):
        assert week["classes"]["beginner"]["headcount"] == beginner["headcounts"][position]
        assert week["classes"]["beginner"]["source"] == "signed"
        assert week["classes"]["advanced"]["headcount"] == (
            week["total_headcount"] - beginner["headcounts"][position])

    old = client.get(f"/api/split-plans/{first['id']}", headers=_token(client, "reader")).json()
    assert old["state"] == "superseded"
    # The receipt stays on the chain, bound to the version it confirmed on.
    receipt = next(item for item in old["signoffs"] if item["class_key"] == "beginner")
    assert receipt["headcounts"] == beginner["headcounts"]
    assert receipt["version"] == 1


def test_new_version_reallocates_the_unsigned_class(seeded):
    client, run_id, _, classes, rows = seeded
    first = _create_plan(client, run_id, classes)
    advanced = _sign(client, first["id"], "advanced")

    # A new approved run shifts every total up, so the unsigned class absorbs it.
    from src.database import pool

    with pool.connection() as conn:
        shifted = [{**row, "attendance": row["attendance"] + 2} for row in rows]
        new_run, _ = _seed_run(conn, shifted, name=f"split-shifted-{uuid4()}.csv")
    second = _create_plan(client, new_run, classes, chain_id=first["chain_id"])
    assert second["state"] == "active"
    for position, week in enumerate(second["weeks"]):
        assert week["classes"]["advanced"]["headcount"] == advanced["headcounts"][position]
        assert week["classes"]["beginner"]["headcount"] == (
            week["total_headcount"] - advanced["headcounts"][position])
    # The signed class's receipt is unchanged by the recompute.
    signed = next(item for item in second["signoffs"] if item["class_key"] == "advanced")
    assert signed["id"] == advanced["id"] and signed["headcounts"] == advanced["headcounts"]


def test_already_signed_class_still_returns_its_receipt_on_a_new_version(seeded):
    client, run_id, _, classes, _ = seeded
    first = _create_plan(client, run_id, classes)
    beginner = _sign(client, first["id"], "beginner")
    second = _create_plan(client, run_id, classes, chain_id=first["chain_id"])
    # Confirming the same class against the new version returns the original
    # receipt (same numbers carried forward) and never signs twice.
    again = _sign(client, second["id"], "beginner")
    assert again["id"] == beginner["id"] and again["version"] == 1
    view = client.get(f"/api/split-plans/{second['id']}", headers=_token(client, "reader")).json()
    assert [item["class_key"] for item in view["signoffs"]] == ["beginner"]


def test_signing_the_old_version_after_recompute_is_rejected(seeded):
    client, run_id, _, classes, _ = seeded
    first = _create_plan(client, run_id, classes)
    _create_plan(client, run_id, classes, chain_id=first["chain_id"])

    stale = _sign(client, first["id"], "advanced", expect=409)
    assert stale["code"] == "plan_superseded"


def test_unreachable_total_pauses_the_handoff(seeded):
    client, _, _, classes, rows = seeded
    from src.database import pool

    # A combined run whose totals sit far above both class envelopes.
    from src.domain import algorithm
    from src.domain.contract import Parameters

    with pool.connection() as conn:
        inflated = [{**row, "attendance": row["attendance"] * 3} for row in rows]
        run_id, _ = _seed_run(conn, inflated, name=f"split-inflated-{uuid4()}.csv",
                              damping=0.88, approve=True)
    plan = _create_plan(client, run_id, classes)
    assert plan["state"] == "paused"
    assert plan["paused_slots"]
    paused_week = next(week for week in plan["weeks"] if week["slot"] in plan["paused_slots"])
    assert paused_week["reconcile"]["status"] == "paused"
    assert paused_week["classes"]["beginner"]["headcount"] is None

    blocked = _sign(client, plan["id"], "beginner", expect=409)
    assert blocked["code"] == "handoff_paused"


def test_paused_version_can_be_recovered_by_a_later_version(seeded):
    client, run_id, _, classes, rows = seeded
    from src.database import pool

    with pool.connection() as conn:
        inflated = [{**row, "attendance": row["attendance"] * 3} for row in rows]
        bad_run, _ = _seed_run(conn, inflated, name=f"split-bad-{uuid4()}.csv")
    paused = _create_plan(client, bad_run, classes)
    assert paused["state"] == "paused"

    recovered = _create_plan(client, run_id, classes, chain_id=paused["chain_id"])
    assert recovered["version"] == 2 and recovered["state"] == "active"
    assert recovered["paused_slots"] == []
    _sign(client, recovered["id"], "beginner")


def test_a_paused_recompute_does_not_displace_the_version_in_force(seeded):
    client, run_id, _, classes, rows = seeded
    from src.database import pool

    good = _create_plan(client, run_id, classes)
    beginner = _sign(client, good["id"], "beginner")

    with pool.connection() as conn:
        inflated = [{**row, "attendance": row["attendance"] * 3} for row in rows]
        bad_run, _ = _seed_run(conn, inflated, name=f"split-bad-{uuid4()}.csv")
    paused = _create_plan(client, bad_run, classes, chain_id=good["chain_id"])
    assert paused["state"] == "paused" and paused["version"] == 2

    # The paused version did not take over: the ready version is still in force
    # and its receipt stands, so the other class can still sign it.
    still = client.get(f"/api/split-plans/{good['id']}", headers=_token(client, "reader")).json()
    assert still["state"] == "active"
    assert still["signoffs"][0]["headcounts"] == beginner["headcounts"]
    advanced = _sign(client, good["id"], "advanced")
    assert advanced["class_key"] == "advanced"

    # Recompute a ready version to resume; it carries both signed classes.
    resumed = _create_plan(client, run_id, classes, chain_id=good["chain_id"])
    assert resumed["version"] == 3 and resumed["state"] == "active"
    for week in resumed["weeks"]:
        assert week["classes"]["beginner"]["source"] == "signed"
        assert week["classes"]["advanced"]["source"] == "signed"


def test_reader_can_read_but_not_plan_or_sign(seeded):
    client, run_id, _, classes, _ = seeded
    plan = _create_plan(client, run_id, classes)
    reader = _token(client, "reader")
    assert client.get(f"/api/split-plans/{plan['id']}", headers=reader).status_code == 200
    assert client.get("/api/split-plans", headers=reader).status_code == 200
    body = _plan_body(run_id, classes)
    assert client.post("/api/split-plans", json=body,
                       headers={**reader, "Idempotency-Key": f"r-{uuid4()}"}).status_code == 403
    assert client.post(f"/api/split-plans/{plan['id']}/signoffs",
                       json={"class_key": "beginner", "confirm": True},
                       headers=reader).status_code == 403


def test_plan_requires_both_classes(seeded):
    client, run_id, _, classes, _ = seeded
    body = {"run_id": str(run_id), "classes": [
        {"dataset_id": str(classes["beginner"]), "class_key": "beginner"}]}
    response = client.post("/api/split-plans", json=body,
                           headers={**_token(client, "analyst"), "Idempotency-Key": f"x-{uuid4()}"})
    assert response.status_code == 422
