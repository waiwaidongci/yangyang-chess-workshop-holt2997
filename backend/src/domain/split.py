"""Split the combined chess-class forecast into the two class prep lists.

The approved run predicts the *combined* Saturday sign-in.  Each class also has
its own sign-in history, so both classes are forecast separately with the same
damped Holt settings.  For every future week the combined forecast is the total
the handoff must seat.  A class that has not signed yet is moved inside its own
backtest error envelope until the class numbers add up to that total.

When several allocations reach the total, the class with the better backtest
(``backtest_mae``) is moved as little as possible; ties keep the canonical class
order.  A week whose total cannot be reached at all stays paused, which pauses
the new handoff until a later recomputed version reconciles.

Everything here is pure: it takes plain observations and returns plain
dictionaries ready for JSON storage.
"""
import math

import numpy as np

from src.domain import algorithm
from src.domain.numeric import number


HORIZON = algorithm.HORIZON
BACKTEST_ORIGINS = algorithm.BACKTEST_ORIGINS
MIN_ROWS = 36
MIN_HEADCOUNT = 0
MAX_HEADCOUNT = 150
CLASSES = ("beginner", "advanced")
TOLERANCE = 1e-9


class SplitError(ValueError):
    """Input that cannot be turned into a split handoff."""


def _round_half_up(value):
    return int(math.floor(float(value) + 0.5))


def _observed(rows):
    ordered = sorted(rows, key=lambda row: row["slot"])
    try:
        observed = np.asarray([row["attendance"] for row in ordered], dtype=float)
    except (KeyError, TypeError):
        raise SplitError("Every class observation needs an integer attendance.") from None
    if len(observed) < MIN_ROWS or np.ptp(observed) < 2:
        raise SplitError(
            f"Provide at least {MIN_ROWS} weekly class sign-ins with varying attendance."
        )
    if any(right["slot"] != left["slot"] + 1 for left, right in zip(ordered, ordered[1:])):
        raise SplitError("Chess course weeks must be consecutive.")
    return ordered, observed


def combined_window(records):
    """The approved run's six-week combined forecast, in slot order."""
    window = sorted(records, key=lambda row: row["forecast_slot"])
    if len(window) != HORIZON:
        raise SplitError(f"The approved run must publish exactly {HORIZON} weeks.")
    slots = [int(row["forecast_slot"]) for row in window]
    if any(right != left + 1 for left, right in zip(slots, slots[1:])):
        raise SplitError("The approved run's forecast weeks must be consecutive.")
    forecast = [number(row["expected_attendance"]) for row in window]
    return slots, forecast, [_round_half_up(value) for value in forecast]


def class_backtest(rows, damping):
    """Forecast one class and summarise its backtest error bounds.

    The three holdout origins match :func:`algorithm.evaluate`.  The signed
    residual (actual minus fitted) over every origin and every horizon position
    gives the class's lower and upper backtest error.  Those bounds are what an
    unsigned class may be moved inside when the class numbers are reconciled
    against the combined total.
    """
    ordered, observed = _observed(rows)
    _, forecast = algorithm.predict(observed, damping)
    forecast = [number(value) for value in forecast]

    residuals = [[] for _ in range(HORIZON)]
    for cut in range(len(observed) - HORIZON * BACKTEST_ORIGINS, len(observed), HORIZON):
        _, fitted = algorithm.predict(observed[:cut], damping)
        actual = observed[cut:cut + HORIZON]
        for position, value in enumerate(actual - np.asarray(fitted, dtype=float)):
            residuals[position].append(number(value))

    pooled = [error for values in residuals for error in values]
    low = number(min(pooled))
    high = number(max(pooled))
    mae = number(np.mean([abs(error) for error in pooled]))
    return {
        "forecast_slots": [int(row["slot"]) for row in ordered[-HORIZON:]],
        "forecast": forecast,
        "error_low": low,
        "error_high": high,
        "residuals": [[number(error) for error in values] for values in residuals],
        "backtest_mae": mae,
        "origins": len(residuals[0]),
        "sign_ins": len(ordered),
    }


def class_range(forecast, low_error, high_error):
    """Whole headcounts inside one class's backtest error bounds.

    The range is rounded outwards so its ends are reachable, and it always
    covers the class's own point forecast: the forecast itself is a valid
    starting split even when every backtest residual was one-sided.
    """
    low = math.floor(float(forecast) + float(low_error) + TOLERANCE)
    high = math.ceil(float(forecast) + float(high_error) - TOLERANCE)
    point = _round_half_up(forecast)
    low = min(low, point)
    high = max(high, point)
    return max(MIN_HEADCOUNT, low), min(MAX_HEADCOUNT, high)


def _allocate(remaining, classes):
    """The preferred whole allocation, or ``None``.

    ``classes`` is ordered by preference: the class with the better backtest
    first.  Among all allocations that reach ``remaining``, the winner moves the
    first class as little as possible, then the next, and only then prefers the
    lower headcounts.  So a choice that keeps the more accurate class in place
    always beats one that shifts it.
    """
    count = len(classes)
    suffix_low = [0] * (count + 1)
    suffix_high = [0] * (count + 1)
    for index in range(count - 1, -1, -1):
        suffix_low[index] = suffix_low[index + 1] + classes[index]["low"]
        suffix_high[index] = suffix_high[index + 1] + classes[index]["high"]

    chosen = [None] * count
    best = [None]

    def walk(index, need, movements):
        if index == count:
            if need == 0:
                key = (movements, tuple(chosen))
                if best[0] is None or key < best[0]:
                    best[0] = key
            return
        entry = classes[index]
        start = max(entry["low"], need - suffix_high[index + 1])
        stop = min(entry["high"], need - suffix_low[index + 1])
        if start > stop:
            return
        # Try the value nearest this class's own forecast first; the caller still
        # compares the full movement vector, so a worse first move can still win.
        candidates = sorted(range(start, stop + 1),
                            key=lambda value: (abs(value - entry["forecast"]), value))
        for value in candidates:
            chosen[index] = value
            walk(index + 1, need - value, movements + (abs(value - entry["forecast"]),))
        chosen[index] = None

    walk(0, remaining, ())
    return list(best[0][1]) if best[0] is not None else None


def reconcile_week(slot, total, classes):
    """Fix each class's headcount for one week against a combined total.

    ``classes`` maps every class to ``forecast``, ``error_low``, ``error_high``,
    ``backtest_mae`` and an optional ``headcount`` already signed in an earlier
    version.  Signed classes keep their number; the rest are adjusted.
    """
    details = {}
    for key, entry in classes.items():
        low, high = class_range(entry["forecast"], entry["error_low"], entry["error_high"])
        details[key] = {
            "forecast": number(entry["forecast"]),
            "error_low": number(entry["error_low"]),
            "error_high": number(entry["error_high"]),
            "low": low,
            "high": high,
            "point": _round_half_up(entry["forecast"]),
            "headcount": entry.get("headcount"),
            "source": "signed" if entry.get("headcount") is not None else None,
        }

    fixed_total = sum(item["headcount"] for item in details.values()
                      if item["headcount"] is not None)
    adjustable = sorted(
        (key for key, item in details.items() if item["headcount"] is None),
        key=lambda key: (classes[key]["backtest_mae"], CLASSES.index(key)),
    )

    status, reason = "ready", None
    if not adjustable:
        if fixed_total != total:
            status, reason = "paused", "signed_total_mismatch"
    else:
        allocation = _allocate(total - fixed_total, [
            {"low": details[key]["low"], "high": details[key]["high"],
             "forecast": classes[key]["forecast"]}
            for key in adjustable
        ])
        if allocation is None:
            status, reason = "paused", "total_out_of_bounds"
        else:
            for key, value in zip(adjustable, allocation):
                details[key]["headcount"] = value
                details[key]["source"] = "reconciled"

    for key, item in details.items():
        item["adjustment"] = (item["headcount"] - item["point"]
                              if item["headcount"] is not None else None)

    return {
        "slot": int(slot),
        "total_headcount": int(total),
        "reconcile": {
            "status": status,
            "reason": reason,
            "signed_total": fixed_total,
            "remaining": total - fixed_total if adjustable else 0,
            "adjustable": adjustable,
        },
        "classes": details,
    }


def build_weeks(slots, totals, class_series, signed_headcounts):
    """Reconcile all six weeks; pause the plan if any week cannot be met."""
    weeks = []
    for position, slot in enumerate(slots):
        classes = {}
        for key in CLASSES:
            series = class_series[key]
            classes[key] = {
                "forecast": series["forecast"][position],
                # The class's pooled backtest error bounds apply to every week.
                "error_low": series["error_low"],
                "error_high": series["error_high"],
                "backtest_mae": series["backtest_mae"],
                # A class signed in an earlier version keeps its original number.
                "headcount": signed_headcounts.get(key, [None] * HORIZON)[position],
            }
        weeks.append(reconcile_week(slot, totals[position], classes))

    paused = [week["slot"] for week in weeks if week["reconcile"]["status"] != "ready"]
    return weeks, ("paused" if paused else "active"), paused
