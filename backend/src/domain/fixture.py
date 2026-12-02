"""Sample observations for the documented workflow."""
import numpy as np


def observation(i, rng):
    level = 28 + 0.058 * i + 4.8 * np.sin(i / 19) + 2.6 * np.cos(i / 33)
    attendance = int(round(level + rng.normal(0, 1.1)))
    return {"slot": 90 + i, "attendance": attendance}


def sample_rows():
    rng = np.random.default_rng(763)
    rows = []
    for i in range(180):
        fields = observation(i, rng)
        values = {key: value.item() if isinstance(value, np.generic) else value for key, value in fields.items()}
        rows.append({"id": f"chess-work-{i + 1:03d}", **values})
    return rows
