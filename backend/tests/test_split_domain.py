"""Pure checks for the split reconciliation rules (no storage needed)."""
import itertools
import math
import random

import pytest

from src.domain import split


def _brute_force(total, entries):
    """Every assignment inside the bounds, ranked by the documented preference.

    Entries are already ordered by preference (better backtest first).  The
    winner minimises the movement vector lexicographically, then the values.
    """
    best = None
    for values in itertools.product(*[range(entry["low"], entry["high"] + 1) for entry in entries]):
        if sum(values) != total:
            continue
        movements = tuple(abs(value - entry["forecast"]) for value, entry in zip(values, entries))
        key = (movements, values)
        if best is None or key < best:
            best = key
    return best


def test_class_range_covers_the_point_forecast():
    # forecast 20.4, errors [-1.3, 2.6]: 19..23 covers the rounded point 20.
    assert split.class_range(20.4, -1.3, 2.6) == (19, 23)
    # A one-sided envelope still includes the point forecast.
    assert split.class_range(20.0, -3.0, -1.0) == (17, 20)
    assert split.class_range(20.0, -0.1, -0.1) == (19, 20)
    # Clamped to the observable range.
    assert split.class_range(1.0, -5.0, 3.0) == (0, 4)
    assert split.class_range(149.0, -1.0, 6.0) == (148, 150)


def test_allocation_prefers_moving_the_better_class_least():
    # The first (more accurate) class stays put; the second absorbs the shift.
    allocation = split._allocate(44, [
        {"low": 18, "high": 22, "forecast": 20.0},
        {"low": 16, "high": 24, "forecast": 20.0},
    ])
    assert allocation == [20, 24]
    # Within reach the better class is untouched even at a small total shift.
    assert split._allocate(40, [
        {"low": 18, "high": 22, "forecast": 20.0},
        {"low": 16, "high": 24, "forecast": 20.0},
    ]) == [20, 20]
    # When it must move, it moves as little as possible.
    assert split._allocate(45, [
        {"low": 18, "high": 22, "forecast": 20.0},
        {"low": 16, "high": 24, "forecast": 20.0},
    ]) == [21, 24]
    assert split._allocate(46, [
        {"low": 18, "high": 22, "forecast": 20.0},
        {"low": 16, "high": 24, "forecast": 20.0},
    ]) == [22, 24]


def test_allocation_matches_brute_force():
    rng = random.Random(7)
    for _ in range(400):
        entries = []
        for _ in range(2):
            forecast = rng.uniform(0, 40)
            entries.append({
                "forecast": forecast,
                "low": max(0, math.floor(forecast - rng.uniform(0, 6))),
                "high": math.floor(forecast + rng.uniform(0, 6)),
            })
        if any(entry["low"] > entry["high"] for entry in entries):
            continue
        lowest = sum(entry["low"] for entry in entries)
        highest = sum(entry["high"] for entry in entries)
        total = rng.randint(lowest, highest)
        expected = _brute_force(total, entries)
        allocation = split._allocate(total, entries)
        assert allocation is not None and sum(allocation) == total
        movements = tuple(abs(value - entry["forecast"]) for value, entry in zip(allocation, entries))
        assert (movements, tuple(allocation)) == expected


def test_unreachable_total_returns_nothing():
    assert split._allocate(100, [{"low": 18, "high": 22, "forecast": 20.0},
                                 {"low": 16, "high": 24, "forecast": 20.0}]) is None


def test_better_backtest_class_is_moved_less():
    classes = {
        "beginner": {"forecast": 20.0, "error_low": -2.0, "error_high": 2.0, "backtest_mae": 0.9},
        "advanced": {"forecast": 20.0, "error_low": -4.0, "error_high": 4.0, "backtest_mae": 2.5},
    }
    week = split.reconcile_week(101, 44, classes)
    assert week["reconcile"]["status"] == "ready"
    assert week["classes"]["beginner"]["headcount"] == 20
    assert week["classes"]["advanced"]["headcount"] == 24
    assert week["reconcile"]["adjustable"] == ["beginner", "advanced"]


def test_signed_class_keeps_its_number():
    classes = {
        "beginner": {"forecast": 20.0, "error_low": -2.0, "error_high": 2.0,
                     "backtest_mae": 0.9, "headcount": 23},
        "advanced": {"forecast": 18.0, "error_low": -3.0, "error_high": 5.0, "backtest_mae": 2.0},
    }
    week = split.reconcile_week(101, 44, classes)
    assert week["classes"]["beginner"]["headcount"] == 23
    assert week["classes"]["beginner"]["source"] == "signed"
    assert week["classes"]["advanced"]["headcount"] == 21
    assert week["classes"]["advanced"]["source"] == "reconciled"
    assert week["reconcile"]["adjustable"] == ["advanced"]
    assert week["reconcile"]["signed_total"] == 23


def test_signed_class_outside_the_bounds_still_keeps_its_number():
    classes = {
        "beginner": {"forecast": 20.0, "error_low": -1.0, "error_high": 1.0,
                     "backtest_mae": 0.9, "headcount": 27},
        "advanced": {"forecast": 18.0, "error_low": -3.0, "error_high": 5.0, "backtest_mae": 2.0},
    }
    week = split.reconcile_week(101, 45, classes)
    assert week["classes"]["beginner"]["headcount"] == 27
    assert week["classes"]["advanced"]["headcount"] == 18


def test_unreachable_total_pauses_the_week():
    classes = {
        "beginner": {"forecast": 20.0, "error_low": -1.0, "error_high": 1.0, "backtest_mae": 0.9},
        "advanced": {"forecast": 20.0, "error_low": -1.0, "error_high": 1.0, "backtest_mae": 2.0},
    }
    week = split.reconcile_week(101, 90, classes)
    assert week["reconcile"]["status"] == "paused"
    assert week["reconcile"]["reason"] == "total_out_of_bounds"
    assert week["classes"]["beginner"]["headcount"] is None


def test_both_classes_signed_but_totals_drift_pauses():
    classes = {
        "beginner": {"forecast": 20.0, "error_low": -1.0, "error_high": 1.0,
                     "backtest_mae": 0.9, "headcount": 20},
        "advanced": {"forecast": 20.0, "error_low": -1.0, "error_high": 1.0,
                     "backtest_mae": 2.0, "headcount": 20},
    }
    week = split.reconcile_week(101, 43, classes)
    assert week["reconcile"]["status"] == "paused"
    assert week["reconcile"]["reason"] == "signed_total_mismatch"


def test_plan_pauses_when_any_week_fails():
    series = {
        key: {"forecast": [20.0] * 6, "error_low": -1.0, "error_high": 1.0,
              "backtest_mae": 1.0 + index}
        for index, key in enumerate(split.CLASSES)
    }
    totals = [40, 40, 40, 40, 40, 90]
    weeks, state, paused = split.build_weeks(list(range(101, 107)), totals, series, {})
    assert state == "paused"
    assert paused == [106]
    assert weeks[0]["reconcile"]["status"] == "ready"
    assert weeks[0]["classes"]["beginner"]["headcount"] == 20


def test_build_weeks_carries_a_signed_class():
    series = {
        "beginner": {"forecast": [20.0] * 6, "error_low": -1.0, "error_high": 1.0,
                     "backtest_mae": 0.8},
        "advanced": {"forecast": [20.0] * 6, "error_low": -3.0, "error_high": 3.0,
                     "backtest_mae": 2.2},
    }
    signed = {"beginner": [22, 22, 22, 22, 22, 22]}
    weeks, state, paused = split.build_weeks(list(range(101, 107)), [40] * 6, series, signed)
    assert state == "active" and paused == []
    for week in weeks:
        assert week["classes"]["beginner"]["headcount"] == 22
        assert week["classes"]["advanced"]["headcount"] == 18


def test_short_or_irregular_class_history_is_rejected():
    with pytest.raises(split.SplitError):
        split.class_backtest([{"slot": index, "attendance": 20 + index % 3} for index in range(20)], 0.88)
    uneven = [{"slot": index * 2, "attendance": 20 + index % 5} for index in range(40)]
    with pytest.raises(split.SplitError):
        split.class_backtest(uneven, 0.88)


def test_class_backtest_reports_pooled_bounds_and_mae():
    from src.domain.fixture import sample_rows

    rows = sample_rows()
    series = split.class_backtest(rows, 0.88)
    assert len(series["forecast"]) == split.HORIZON
    assert len(series["residuals"]) == split.HORIZON
    assert series["origins"] == split.BACKTEST_ORIGINS
    pooled = [error for values in series["residuals"] for error in values]
    assert series["error_low"] == min(pooled)
    assert series["error_high"] == max(pooled)
    assert series["error_low"] <= 0 <= series["error_high"]
    mean_abs = sum(abs(error) for error in pooled) / len(pooled)
    assert series["backtest_mae"] == round(mean_abs, 6)


def test_a_more_accurate_class_has_a_smaller_mae():
    import numpy as np

    from src.domain.fixture import observation

    rng = np.random.default_rng(763)
    clean, noisy = [], []
    for index in range(180):
        fields = observation(index, rng)
        clean.append({"id": f"c-{index}", "slot": 90 + index, "attendance": int(fields["attendance"])})
        noisy.append({"id": f"n-{index}", "slot": 90 + index,
                      "attendance": int(round(fields["attendance"] + 6 * np.sin(index * 2.1)))})
    tight = split.class_backtest(clean, 0.88)
    loose = split.class_backtest(noisy, 0.88)
    assert tight["backtest_mae"] < loose["backtest_mae"]


def test_combined_window_is_ordered_and_whole():
    records = [{"id": str(slot), "forecast_slot": 100 + index, "expected_attendance": 30.4 + index}
               for index, slot in enumerate(range(6))]
    slots, forecast, totals = split.combined_window(list(reversed(records)))
    assert slots == list(range(100, 106))
    assert totals == [30, 31, 32, 33, 34, 35]
    assert forecast[0] == 30.4
    with pytest.raises(split.SplitError):
        split.combined_window(records[:-1])
