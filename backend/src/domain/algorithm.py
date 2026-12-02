"""Reserve equipment and rooms from damped weekly chess-class projections."""

import numpy as np
from statsmodels.tsa.holtwinters import Holt

from src.domain.numeric import matrix, number


HORIZON = 6
BACKTEST_ORIGINS = 3
MAIN_ROOM_SEATS = 44
SHARED_ROOM_SEATS = 36
SHARED_ROOM_INTERVAL = 4


def predict(history, damping):
    model = Holt(history, damped_trend=True, initialization_method="estimated").fit(
        damping_trend=damping, optimized=True
    )
    return model, np.maximum(0.0, model.forecast(HORIZON))


def evaluate(rows, params):
    rows = sorted(rows, key=lambda row: row["slot"])
    observed = matrix(rows, ["attendance"]).ravel()
    if len(observed) < 36 or np.ptp(observed) < 2:
        raise ValueError("Provide at least 36 weekly sign-ins with varying attendance.")
    if any(right["slot"] != left["slot"] + 1 for left, right in zip(rows, rows[1:])):
        raise ValueError("Chess course weeks must be consecutive.")
    absolute_errors, baseline = [], []
    for cut in range(len(rows) - HORIZON * BACKTEST_ORIGINS, len(rows), HORIZON):
        _, values = predict(observed[:cut], params.damping)
        actual = observed[cut:cut + HORIZON]
        absolute_errors.extend(np.abs(actual - values))
        baseline.extend(np.abs(actual - observed[cut - 1]))

    margin = float(np.quantile(absolute_errors, 0.8))
    model, forecast = predict(observed, params.damping)
    records = []
    for week, expected in enumerate(forecast, start=1):
        slot = rows[-1]["slot"] + week
        planned = int(np.ceil(expected + margin))
        available = SHARED_ROOM_SEATS if slot % SHARED_ROOM_INTERVAL == 0 else MAIN_ROOM_SEATS
        spillover = planned > available
        records.append({
            "id": f"chess-week-{slot}", "forecast_slot": slot, "expected_attendance": number(expected),
            "planned_seats": planned, "reserved_boards": (planned + 1) // 2,
            "available_main_room_seats": available,
            "classroom": "main_and_spillover" if spillover else "main_room",
            "review": spillover,
        })

    return {
        "metrics": {"holdout_attendance_mae": number(np.mean(absolute_errors)),
                    "persistence_attendance_mae": number(np.mean(baseline))},
        "diagnostics": {"horizon_weeks": HORIZON, "holdout_origin_count": BACKTEST_ORIGINS,
                        "room_capacity": MAIN_ROOM_SEATS, "shared_room_capacity": SHARED_ROOM_SEATS,
                        "shared_room_interval_weeks": SHARED_ROOM_INTERVAL, "staffing_margin": number(margin),
                        "smoothing_level": number(model.params["smoothing_level"]),
                        "smoothing_trend": number(model.params["smoothing_trend"]),
                        "damping_trend": number(model.params["damping_trend"])},
        "records": records,
    }
