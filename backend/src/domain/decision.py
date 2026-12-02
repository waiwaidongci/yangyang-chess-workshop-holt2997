"""Handoff criterion for 社区棋课到课量预测."""


RULE = {"metric": 'holdout_attendance_mae', "operator": '<=', "threshold": 8,
        "success_action": 'reserve_chess_classroom_and_boards', "fallback_action": 'check_chess_capacity_with_instructors'}


def handoff(result):
    value = result["metrics"][RULE["metric"]]
    eligible = value <= RULE["threshold"]
    return {
        **RULE, "observed": value, "eligible": eligible,
        "action": RULE["success_action"] if eligible else RULE["fallback_action"],
        "review_ids": [row["id"] for row in result["records"] if row["review"]],
    }
