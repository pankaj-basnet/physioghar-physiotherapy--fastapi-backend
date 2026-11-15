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


#: How long after a visit's start the therapist may still act before the visit
#: is read as "no response" (SCRUM-126). The mobile and web clients mirror this
#: number; change them together.
NO_RESPONSE_GRACE_MINUTES = 60


def _slot_start(row) -> datetime | None:
    """A session's slot start as naive Nepal wall-clock, from a Prisma row or a
    dict (date as datetime/date/"YYYY-MM-DD", time as "HH:MM")."""
    get = row.get if isinstance(row, dict) else lambda k, d=None: getattr(row, k, d)
    day, time = get("date"), get("time")
    try:
        if isinstance(day, str):
            day = datetime.strptime(day[:10], "%Y-%m-%d")
        hours, minutes = (int(part) for part in str(time).split(":")[:2])
        return datetime(day.year, day.month, day.day, hours, minutes)
    except (ValueError, AttributeError, TypeError):
        return None


def is_no_response(row, now: datetime | None = None) -> bool:
    """Whether a visit has passed with no word from the therapist.

    Derived, never stored: still exactly ``SCHEDULED`` (a therapist who asked to
    reschedule or decline has answered, a started visit is not scheduled) and
    the slot start plus the grace is behind us in Nepal time. An unreadable slot
    is never "no response".
    """
    get = row.get if isinstance(row, dict) else lambda k, d=None: getattr(row, k, d)
    status = get("status")
    if str(getattr(status, "value", status) or "") != "SCHEDULED":
        return False
    start = _slot_start(row)
    if start is None:
        return False
    return (now or nepal_now()) > start + timedelta(minutes=NO_RESPONSE_GRACE_MINUTES)
