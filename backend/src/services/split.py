"""Split planning and per-class sign-off on top of an approved run.

A plan snapshots the approved run's six-week combined window, both class
forecasts and their backtest envelopes.  Every week is reconciled once when the
plan is made.  A new version in the same chain keeps the headcount of any class
that already signed and re-allocates the other class against the new total; when
a week cannot be reconciled the version is paused and may not be signed.

Signing is decided on the numbers in force when the receipt is confirmed.  Each
class signs separately; a retried confirmation returns the original receipt and
never signs the same class twice.  A freshly computed version and a sign-off
race on the same chain lock, so a receipt only ever attaches to the version that
was active when it confirmed.
"""
import hashlib
import json

from psycopg import errors as pg_errors

from src.database import pool
from src.domain import decision, split
from src.enums import RunState, Verdict
from src.errors import Problem
from src.models import audit, datasets, reviews, runs
from src.models import split as store


# Serialises version creation and sign-off confirmation on one chain.
SPLIT_LOCK = 71931


def _digest(payload):
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(),
    ).hexdigest()


def _gate(report):
    try:
        observed = float(report["metrics"][decision.RULE["metric"]])
    except (KeyError, TypeError, ValueError):
        raise Problem(409, "run_metrics_missing", "The approved run has no holdout MAE to gate on.") from None
    return {
        "metric": decision.RULE["metric"],
        "operator": decision.RULE["operator"],
        "threshold": decision.RULE["threshold"],
        "observed": observed,
        "eligible": observed <= decision.RULE["threshold"],
    }


def _approved_run(conn, run_id):
    run = runs.retrieve(conn, run_id)
    if run is None:
        raise Problem(404, "run_missing", "Run was not found.")
    if run["state"] != RunState.SUCCEEDED:
        raise Problem(409, "run_not_complete", "The split handoff requires a successful run.")
    review = reviews.retrieve(conn, run_id)
    if review is None or review["verdict"] != Verdict.APPROVE:
        raise Problem(409, "run_not_approved", "The split handoff requires a reviewer-approved run.")
    gate = _gate(run["report"])
    if not gate["eligible"]:
        raise Problem(409, "gate_not_met", "The original holdout error gate is still not met.")
    return run, gate


def _class_sources(conn, run, classes):
    """Dataset ids per class, defaulting to the combined batch for a missing class."""
    resolved = {}
    for entry in classes:
        dataset = datasets.retrieve(conn, entry.dataset_id)
        if dataset is None:
            raise Problem(404, "dataset_missing", f"The {entry.class_key} sign-in batch was not found.")
        resolved[entry.class_key] = dataset
    return resolved


def _class_series(resolved, damping):
    series = {}
    for key, dataset in resolved.items():
        try:
            series[key] = split.class_backtest(dataset["rows"], damping)
        except split.SplitError as error:
            raise Problem(422, "class_backtest_unusable", f"{key}: {error}") from None
    return series


def _signed_headcounts(conn, chain_id):
    """The class numbers already signed anywhere in the chain, if any."""
    return {row["class_key"]: list(row["headcounts"])
            for row in store.chain_signoffs(conn, chain_id)}


def create_plan(data, actor_id, key):
    with pool.connection() as conn:
        run, gate = _approved_run(conn, data.run_id)
        try:
            damping = float(run["parameters"]["damping"])
        except (KeyError, TypeError):
            raise Problem(409, "run_parameters_missing", "The approved run has no usable damping.") from None
        resolved = _class_sources(conn, run, data.classes)
        series = _class_series(resolved, damping)

        records = run["report"]["artifact"]["records"]
        try:
            slots, combined, totals = split.combined_window(records)
        except split.SplitError as error:
            raise Problem(422, "combined_window_unusable", str(error)) from None

        chain_id = data.chain_id
        if chain_id is None:
            # A fresh chain starts from the run's own dataset as its identity.
            chain_id = run["dataset_id"]
        elif not store.chain_exists(conn, chain_id):
            raise Problem(404, "split_chain_missing", "That split chain has no earlier version.")

        conn.execute("SELECT pg_advisory_xact_lock(%s)", (SPLIT_LOCK,))
        digest = _digest({
            "run_id": str(data.run_id), "chain_id": str(chain_id),
            "classes": sorted(
                ({"class_key": entry.class_key, "dataset_id": str(entry.dataset_id)}
                 for entry in data.classes), key=lambda item: item["class_key"],
            ),
        })
        # An earlier request with this key wins outright; do not touch the chain.
        if key is not None:
            replay = store.by_request_key(conn, actor_id, key)
            if replay is not None:
                if replay["request_digest"] != digest:
                    raise Problem(409, "request_key_conflict", "Use a different idempotency key for this plan.")
                return _plan_detail(conn, replay)

        latest = store.latest_plan(conn, chain_id)
        signed = _signed_headcounts(conn, chain_id) if latest is not None else {}
        weeks, state, paused = split.build_weeks(slots, totals, series, signed)

        basis = {
            "combined_forecast": combined,
            "combined_totals": totals,
            "total_source": "approved_run",
            "damping": damping,
            "classes": {
                key: {
                    **{field: value for field, value in series[key].items()
                       if field in ("forecast", "error_low", "error_high", "backtest_mae",
                                    "origins", "sign_ins")},
                    "dataset_id": str(resolved[key]["id"]),
                    "dataset_sha256": resolved[key]["checksum"],
                }
                for key in series
            },
            "carried_signoffs": {key: list(value) for key, value in signed.items()},
            "adjust_order": sorted(
                split.CLASSES, key=lambda key: (series[key]["backtest_mae"], split.CLASSES.index(key)),
            ),
            "paused_slots": paused,
        }
        version = (latest["version"] + 1) if latest is not None else 1
        class_datasets = {key: str(dataset["id"]) for key, dataset in resolved.items()}
        # A ready version replaces the one in force; a paused version stays out
        # of force, so a week it cannot reconcile does not displace the receipts
        # already given for the current handoff.  Supersede before inserting,
        # since only one ready version per chain is allowed to be in force.
        if state == "active":
            conn.execute(
                "UPDATE split_plans SET state='superseded' WHERE chain_id=%s AND state='active'",
                (chain_id,),
            )
        record, created = store.insert_plan(
            conn, chain_id=chain_id, version=version, run_id=data.run_id,
            dataset_id=run["dataset_id"], damping=damping, class_datasets=class_datasets,
            forecast_slots=slots, gate=gate, basis=basis, weeks=weeks,
            state=state, actor_id=actor_id, request_key=key, request_digest=digest,
        )
        if record["request_digest"] != digest:
            raise Problem(409, "request_key_conflict", "Use a different idempotency key for this plan.")
        if created:
            audit.record(conn, actor_id, "split.plan_created", record["id"], {
                "chain_id": str(chain_id), "version": version, "state": state,
                "paused_slots": paused, "carried": sorted(signed),
            })
        return _plan_detail(conn, record)


def _signoff_view(row):
    return {
        "id": row["id"], "chain_id": row["chain_id"], "plan_id": row["plan_id"],
        "class_key": row["class_key"], "headcounts": list(row["headcounts"]),
        "receipt": row["receipt"], "signed_at": row["created_at"],
        "version": row.get("version"),
    }


def _plan_detail(conn, record):
    return {
        "id": record["id"], "chain_id": record["chain_id"], "version": record["version"],
        "run_id": record["run_id"], "dataset_id": record["dataset_id"], "state": record["state"],
        "class_datasets": record["class_datasets"], "forecast_slots": list(record["forecast_slots"]),
        "created_at": record["created_at"], "gate": record["gate"], "basis": record["basis"],
        "weeks": record["weeks"],
        "paused_slots": record["basis"].get("paused_slots", []),
        # Every class receipt in the chain; each stays bound to the version it
        # was confirmed on, and later versions carry the same numbers.
        "signoffs": [_signoff_view(row) for row in store.chain_signoffs(conn, record["chain_id"])],
    }


def read_plan(plan_id):
    with pool.connection() as conn:
        record = store.retrieve(conn, plan_id)
        if record is None:
            raise Problem(404, "plan_missing", "Split plan was not found.")
        return _plan_detail(conn, record)


def list_plans(chain_id, limit, offset):
    with pool.connection() as conn:
        records = store.latest(conn, chain_id, limit, offset)
    return [{
        "id": row["id"], "chain_id": row["chain_id"], "version": row["version"],
        "run_id": row["run_id"], "dataset_id": row["dataset_id"], "state": row["state"],
        "class_datasets": row["class_datasets"], "forecast_slots": list(row["forecast_slots"]),
        "created_at": row["created_at"],
    } for row in records]


def read_weeks(plan_id):
    """Read back one week at a time: split headcounts, backtest and receipts."""
    with pool.connection() as conn:
        record = store.retrieve(conn, plan_id)
        if record is None:
            raise Problem(404, "plan_missing", "Split plan was not found.")
        chain_signoffs = store.chain_signoffs(conn, record["chain_id"])

    signed = {row["class_key"]: row for row in chain_signoffs}

    weeks = []
    for position, week in enumerate(record["weeks"]):
        classes = {}
        for key in split.CLASSES:
            entry = week["classes"].get(key)
            if entry is None:
                continue
            classes[key] = {
                "forecast": entry["forecast"],
                "error_low": entry["error_low"],
                "error_high": entry["error_high"],
                "backtest_mae": record["basis"]["classes"][key]["backtest_mae"],
                "dataset_sha256": record["basis"]["classes"][key]["dataset_sha256"],
                "low": entry["low"],
                "high": entry["high"],
                "point": entry["point"],
                "headcount": entry["headcount"],
                "adjustment": entry["adjustment"],
                "source": entry["source"],
                "signed": key in signed,
                "signoff_id": signed[key]["id"] if key in signed else None,
                "signoff_version": signed[key]["version"] if key in signed else None,
            }
        weeks.append({
            "slot": week["slot"],
            "total_headcount": week["total_headcount"],
            "combined_forecast": record["basis"]["combined_forecast"][position],
            "reconcile": week["reconcile"],
            "classes": classes,
        })

    return {
        "plan_id": record["id"], "chain_id": record["chain_id"], "version": record["version"],
        "state": record["state"], "total_source": "approved_run", "gate": record["gate"],
        "adjust_order": record["basis"].get("adjust_order", []),
        "weeks": weeks,
        # Every receipt in the chain, each bound to the version it confirmed on,
        # so the numbers on this version can be traced to what was signed before.
        "signoffs": [_signoff_view(row) for row in chain_signoffs],
    }


def _week_headcounts(record, class_key):
    """The class's numbers as published by this plan, or a conflict if paused."""
    headcounts = []
    for week in record["weeks"]:
        entry = week["classes"].get(class_key)
        if entry is None:
            raise Problem(422, "class_unknown", f"This plan does not split out {class_key}.")
        if entry["headcount"] is None:
            raise Problem(409, "handoff_paused",
                          f"Week {week['slot']} cannot be reconciled, so the new handoff is paused.")
        headcounts.append(int(entry["headcount"]))
    return headcounts


def sign(plan_id, data, actor_id, key):
    with pool.connection() as conn:
        # Read the plan before taking the lock so a missing plan is a clean 404.
        probe = store.retrieve(conn, plan_id)
        if probe is None:
            raise Problem(404, "plan_missing", "Split plan was not found.")
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (SPLIT_LOCK,))
        record = store.retrieve(conn, plan_id, lock=True)
        chain_id = record["chain_id"]

        # A retried confirmation with the same key returns the original receipt.
        if key is not None:
            existing = store.signoff_by_key(conn, chain_id, key)
            if existing is not None:
                if existing["class_key"] != data.class_key:
                    raise Problem(409, "request_key_conflict", "Use a different idempotency key for this class.")
                return _signoff_view(existing)

        # A class signs at most once in a chain; later versions keep its numbers.
        existing = store.signoff_for_class(conn, chain_id, data.class_key)
        if existing is not None:
            return _signoff_view(existing)

        if not data.confirm:
            raise Problem(409, "signoff_unconfirmed", "Confirm the class numbers to sign off.")
        if record["state"] == "paused":
            raise Problem(409, "handoff_paused",
                          "This version cannot reconcile a week; recompute it before signing.")
        # The receipt is stamped with the version in force at confirmation time.
        current = store.current_plan(conn, chain_id)
        if current is None or current["id"] != record["id"]:
            raise Problem(409, "plan_superseded",
                          "A newer version of this handoff is in force; sign that version instead.")
        headcounts = _week_headcounts(record, data.class_key)
        receipt = {
            "plan_id": str(record["id"]), "chain_id": str(chain_id),
            "version": record["version"], "class_key": data.class_key,
            "dataset_sha256": record["basis"]["classes"][data.class_key]["dataset_sha256"],
            "total_source": "approved_run", "totals": [
                week["total_headcount"] for week in record["weeks"]
            ],
            "headcounts": headcounts,
            "reconcile": [week["reconcile"] for week in record["weeks"]],
            "gate": record["gate"],
        }
        row = None
        conflict = False
        try:
            with conn.transaction():
                row = store.insert_signoff(
                    conn, chain_id=chain_id, plan_id=plan_id, class_key=data.class_key,
                    headcounts=headcounts, receipt=receipt, actor_id=actor_id, request_key=key,
                )
        except pg_errors.UniqueViolation:
            # A concurrent confirmation won on either the class or the request
            # key.  Settle it after the failed statement's savepoint rolls back.
            conflict = True
        if conflict or row is None:
            by_key = store.signoff_by_key(conn, chain_id, key) if key is not None else None
            if by_key is not None:
                if by_key["class_key"] != data.class_key:
                    raise Problem(409, "request_key_conflict", "Use a different idempotency key for this class.")
                return _signoff_view(by_key)
            existing = store.signoff_for_class(conn, chain_id, data.class_key)
            if existing is not None:
                # The class was already signed; the retried confirmation returns
                # the original receipt and does not sign it twice.
                return _signoff_view(existing)
            raise Problem(409, "signoff_conflict", "The confirmation could not be completed; retry it.")
        audit.record(conn, actor_id, "split.signed", record["id"],
                     {"class_key": data.class_key, "version": record["version"]})
        return _signoff_view(row)
