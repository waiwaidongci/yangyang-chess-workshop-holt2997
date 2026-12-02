"""Input contract for 社区棋课到课量预测."""
from pydantic import BaseModel, ConfigDict, Field


SLUG = 'yangyang-chess-workshop-holt'
TITLE = '社区棋课到课量预测'
METHOD = '阻尼 Holt 趋势模型'
TEAM = '栖浦社区棋艺学堂的周课志愿者'
WORKFLOW = '两个棋课班每周合并签到。初学班增减会改变接下来几周的趋势，按上周签到准备经常漏掉缓慢变化，按短期增幅直推则容易多留一间教室。'
DOWNSTREAM = '给会议室排程交接未来六周的到课量和棋盘数，遇社区例会占用隔断，按当周可用座位筛出需要加开教室的场次。'
RESOURCE = 'chess-class-attendance'
SAMPLE_FILE = 'chess-saturdays-S9.csv'
MIN_ROWS = 35


PRIMARY_OUTPUT = 'expected_attendance'


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False, strict=True)
    id: str = Field(min_length=1, max_length=48, pattern=r"^[A-Za-z0-9._-]+$")
    slot: int = Field(ge=0, le=10000)
    attendance: int = Field(ge=0, le=150)


class Parameters(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    damping: float = Field(0.88, ge=0.7, le=0.97)


def normalize(rows):
    identifiers = {row["id"] for row in rows}
    if len(identifiers) != len(rows):
        raise ValueError("Observation IDs must be unique within a batch.")
    rows.sort(key=lambda row: row["slot"])
    if any(right["slot"] != left["slot"] + 1 for left, right in zip(rows, rows[1:])):
        raise ValueError("Slots must be consecutive and unique.")
    return rows
