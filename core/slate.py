"""Pacific date keys shared by the board and its readers."""

import pandas as pd


SLATE_TIMEZONE = "America/Los_Angeles"


def slate_day(reference=None):
    stamp = pd.Timestamp.now(tz="UTC") if reference is None else pd.to_datetime(reference, utc=True)
    return stamp.tz_convert(SLATE_TIMEZONE).date().isoformat()
