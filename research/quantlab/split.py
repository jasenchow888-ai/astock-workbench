"""All symbols share an expanding timeline. Labels cannot cross partitions."""

from dataclasses import dataclass

import pandas as pd

TRAIN_DAYS = 360
CALIBRATION_DAYS = 50
TEST_DAYS = 50
EMBARGO_DAYS = 3


@dataclass(frozen=True)
class DateFold:
    train: tuple
    calibration: tuple
    test: tuple

    def labels(self):
        return {
            k: [str(getattr(self, k)[0].date()), str(getattr(self, k)[-1].date())]
            for k in ("train", "calibration", "test")
        }


def walk_forward(
    sessions,
    holdout_start,
    *,
    train_days=TRAIN_DAYS,
    cal_days=CALIBRATION_DAYS,
    test_days=TEST_DAYS,
    embargo=EMBARGO_DAYS,
):
    pre = tuple(d for d in sessions if d < pd.Timestamp(holdout_start))
    start = train_days + cal_days + 2 * embargo
    out = []
    while start + test_days <= len(pre):
        cal_end = start - embargo
        cal_start = cal_end - cal_days
        out.append(
            DateFold(
                pre[: cal_start - embargo],
                pre[cal_start:cal_end],
                pre[start : start + test_days],
            )
        )
        start += test_days
    return out


def terminal(sessions, holdout_start):
    split = pd.Timestamp(holdout_start)
    pre, post = (
        tuple(d for d in sessions if d < split),
        tuple(d for d in sessions if d >= split),
    )
    if len(post) < 110 or post[-1] < split + pd.DateOffset(months=6) - pd.Timedelta(
        days=1
    ):
        raise ValueError(
            "final holdout must cover six calendar months and at least 110 observed sessions"
        )
    cal_end = len(pre) - EMBARGO_DAYS
    cal_start = cal_end - CALIBRATION_DAYS
    if cal_start - EMBARGO_DAYS < TRAIN_DAYS:
        raise ValueError("insufficient pre-holdout training and calibration data")
    return DateFold(pre[: cal_start - EMBARGO_DAYS], pre[cal_start:cal_end], post)


def partition(data, days, label_end):
    # The label endpoint must be observable inside this segment.
    return data[data["day"].isin(days) & data[label_end].le(days[-1])]
