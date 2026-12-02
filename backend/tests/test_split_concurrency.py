"""Concurrency: a recomputed version and a sign-off must not both win on stale numbers.

Version creation and sign-off confirmation take the same transaction-level
advisory lock for a chain.  Whichever confirms second reads the state the first
committed, so a receipt only ever attaches to the version that was active when
it confirmed, and a retried confirmation returns the original receipt instead of
signing the class twice.  These tests drive real concurrent transactions through
the service layer (not HTTP).
"""
import threading
import time
from uuid import uuid4

import pytest
import psycopg

from tests.conftest import requires_db
from tests.test_split_api import _rows, _seed_classes, _seed_run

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
        run_id, _ = _seed_run(conn, rows, name=f"race-combined-{uuid4()}.csv")
        classes = _seed_classes(conn, rows)
        analyst = users.by_username(conn, "analyst")["id"]
        reviewer = users.by_username(conn, "reviewer")["id"]
    yield run_id, classes, analyst, reviewer, rows


def _plan_input(run_id, classes, chain_id=None):
    from src.schemas.split import ClassDataset, PlanInput

    return PlanInput(
        run_id=run_id,
        classes=[ClassDataset(dataset_id=classes[key], class_key=key)
                 for key in ("beginner", "advanced")],
        chain_id=chain_id,
    )


def _sign_input(class_key="beginner"):
    from src.schemas.split import SignoffInput

    return SignoffInput(class_key=class_key, confirm=True)


def _clear():
    from src.database import pool

    with pool.connection() as conn:
        conn.execute("DELETE FROM split_signoffs")
        conn.execute("DELETE FROM split_plans")


def test_version_creation_confirms_before_the_signoff(seeded):
    """A signer that confirms *after* a new version must land on the new version.

    We hold the chain lock in a background transaction that creates version 2
    and only commits once the signer is already waiting.  Without the shared lock
    the signer would read the old active version and stamp a receipt onto a plan
    that has just been superseded.
    """
    from src.config import settings
    from src.database import pool
    from src.errors import Problem
    from src.services import split as service
    from src.services.split import SPLIT_LOCK

    run_id, classes, analyst, reviewer, rows = seeded
    _clear()
    first = service.create_plan(_plan_input(run_id, classes), analyst, f"p1-{uuid4()}")

    version_committed = threading.Event()
    release = threading.Event()
    outcomes = {}

    def create_version_under_lock():
        with psycopg.connect(settings.database_url) as conn:
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (SPLIT_LOCK,))
            from src.models import split as store

            conn.execute(
                "UPDATE split_plans SET state='superseded' WHERE chain_id=%s AND state='active'",
                (first["chain_id"],),
            )
            store.insert_plan(
                conn, chain_id=first["chain_id"], version=2, run_id=run_id,
                dataset_id=first["dataset_id"], damping=0.88,
                class_datasets=first["class_datasets"], forecast_slots=first["forecast_slots"],
                gate=first["gate"], basis={**first["basis"], "paused_slots": []},
                weeks=first["weeks"], state="active", actor_id=analyst,
                request_key=f"under-lock-{uuid4()}", request_digest="0" * 64,
            )
            release.wait(timeout=30)  # hold the lock until the signer is waiting
            conn.commit()
        version_committed.set()

    def do_sign():
        try:
            outcomes["sign"] = service.sign(first["id"], _sign_input(), reviewer, f"s-{uuid4()}")
        except Exception as error:  # noqa: BLE001 - the failure mode is the assertion
            outcomes["sign_error"] = error

    holder = threading.Thread(target=create_version_under_lock)
    holder.start()
    time.sleep(0.4)
    signer = threading.Thread(target=do_sign)
    signer.start()
    time.sleep(0.4)  # the signer is now blocked on the advisory lock
    release.set()
    holder.join(timeout=30)
    signer.join(timeout=30)

    assert version_committed.is_set()
    assert not signer.is_alive(), "signer deadlocked"
    error = outcomes.get("sign_error")
    assert isinstance(error, Problem) and error.code == "plan_superseded"
    assert "sign" not in outcomes

    signed = service.read_plan(first["id"])
    assert signed["signoffs"] == []


def test_concurrent_signoffs_create_one_receipt(seeded):
    """Two reviewers confirming the same class never sign it twice."""
    from src.services import split as service

    run_id, classes, analyst, reviewer, rows = seeded
    _clear()
    plan = service.create_plan(_plan_input(run_id, classes), analyst, f"p-{uuid4()}")

    barrier = threading.Barrier(2)
    outcomes = []

    def do_sign():
        barrier.wait()
        try:
            outcomes.append(service.sign(plan["id"], _sign_input("beginner"), reviewer, f"s-{uuid4()}"))
        except Exception as error:  # noqa: BLE001
            outcomes.append(error)

    workers = [threading.Thread(target=do_sign) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=30)

    receipts = [item for item in outcomes if isinstance(item, dict)]
    assert len(receipts) == 2
    assert receipts[0]["id"] == receipts[1]["id"]
    signed = service.read_plan(plan["id"])
    assert len(signed["signoffs"]) == 1


def test_retried_signoff_after_the_fact_is_not_duplicated(seeded):
    from src.services import split as service

    run_id, classes, analyst, reviewer, rows = seeded
    _clear()
    plan = service.create_plan(_plan_input(run_id, classes), analyst, f"p-{uuid4()}")
    key = f"s-{uuid4()}"
    first = service.sign(plan["id"], _sign_input("advanced"), reviewer, key)
    again = service.sign(plan["id"], _sign_input("advanced"), reviewer, key)
    assert again["id"] == first["id"]
    assert len(service.read_plan(plan["id"])["signoffs"]) == 1
