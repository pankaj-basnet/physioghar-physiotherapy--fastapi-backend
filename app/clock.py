"""Wall-clock time where the visits happen.

Slots are stored as a bare date and "HH:MM" with no offset, meaning Nepal time
-- the therapist's and the patient's. The server, though, may run in UTC (the
container does), and comparing a Nepal "09:00" to a UTC "now" puts the line
between past and future in the wrong place by five hours and forty-five
minutes. Nepal has one zone and no daylight saving, so a fixed offset is exact
and needs no tz database.
"""

from datetime import datetime, timedelta, timezone

NEPAL = timezone(timedelta(hours=5, minutes=45), "Asia/Kathmandu")


def nepal_now() -> datetime:
    """Now in Nepal, naive, to compare with stored slot dates and times."""
    return datetime.now(NEPAL).replace(tzinfo=None)


def slot_is_past(date_str: str, time: str) -> bool:
    """Whether a `YYYY-MM-DD` + `HH:MM` slot has already started."""
    try:
        start = datetime.strptime(f"{date_str} {time}", "%Y-%m-%d %H:%M")
    except ValueError:
        return False
    return start < nepal_now()
