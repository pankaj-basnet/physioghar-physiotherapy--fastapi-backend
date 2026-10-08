"""Wall-clock time where the visits happen.

Slots are stored as a bare date and "HH:MM" with no offset, meaning Nepal time
-- the therapist's and the patient's. The server, though, may run in UTC (the
container does), and comparing a Nepal "09:00" to a UTC "now" puts the line
between past and future in the wrong place by five hours and forty-five
minutes. Nepal has one zone and no daylight saving, so a fixed offset is exact
and needs no tz database.
"""

from datetime import date, datetime, timedelta, timezone

NEPAL = timezone(timedelta(hours=5, minutes=45), "Asia/Kathmandu")


def nepal_now() -> datetime:
    """Now in Nepal, naive, to compare with stored slot dates and times."""
    return datetime.now(NEPAL).replace(tzinfo=None)


def nepal_today() -> date:
    """Today's date in Nepal -- the "today" of every calendar the app shows."""
    return nepal_now().date()


def to_nepal(moment: datetime) -> datetime:
    """A stored instant (createdAt and the like) as Nepal wall-clock, naive.

    Instants are stored in UTC; a naive one is taken to be UTC. Bucketing them
    by their UTC date put everything paid between midnight and 05:45 in Nepal
    on the previous day (and the 1st of a month in the month before).
    """
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(NEPAL).replace(tzinfo=None)


def nepal_midnight_utc(day: date) -> datetime:
    """The UTC instant (aware) at which `day` begins in Nepal.

    For filtering stored instants by a Nepal day, week or month: the 1st of a
    month starts at 18:15 UTC on the last day of the one before.
    """
    return datetime(day.year, day.month, day.day, tzinfo=NEPAL).astimezone(timezone.utc)


def slot_is_past(date_str: str, time: str) -> bool:
    """Whether a `YYYY-MM-DD` + `HH:MM` slot has already started."""
    try:
        start = datetime.strptime(f"{date_str} {time}", "%Y-%m-%d %H:%M")
    except ValueError:
        return False
    return start < nepal_now()
