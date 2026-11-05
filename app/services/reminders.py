"""The visit-reminder pass: who is due a reminder right now, and sending it.

Two reminders per visit, each with a window measured back from the slot's
start on the Nepal clock (`app/clock.py`):

* `H24`: the visit is more than 23 hours and at most 24 hours away,
* `H1`: the visit is more than 30 and at most 60 minutes away.

The scheduler (`reminder_scheduler.py`) runs the pass every minute, so each
window is hit many times; the `SessionReminder` table makes it fire once. The
pass first reads the claims that already exist for the due visits in one query
and skips them, so a settled reminder costs no INSERT. It *claims* the rest by
inserting a row before writing anything, and a unique violation means somebody
already did. That insert is the only lock, so any number of API processes can
run the pass and a restart cannot repeat a reminder. The cost of claiming first
is that a failure after the claim loses that reminder rather than repeating it;
the exception is a shutdown cancel, which gives the claim back so a later pass
can send it.

A visit first seen inside a window is reminded on the next pass, however late in
the window it was booked, so a visit booked 45 minutes ahead gets its booking
confirmation and then the 1H reminder. Moving a visit changes its `slotKey`, so
the new slot is reminded afresh.
"""

import asyncio
import logging
from datetime import date, datetime, time, timedelta
from enum import StrEnum

from prisma import Prisma
from prisma.errors import UniqueViolationError

from app.clock import NEPAL, nepal_now
from app.services.notification_events import (
    NotificationType,
    notify_session_reminder,
)

logger = logging.getLogger(__name__)

RETENTION = timedelta(days=7)
PURGE_INTERVAL = timedelta(hours=1)

# When the old claims were last deleted, on the Nepal clock the pass is given.
_last_purge: datetime | None = None


class ReminderKind(StrEnum):
    H24 = "H24"
    H1 = "H1"


# (kind, lower bound exclusive, upper bound inclusive) on the time to the visit.
WINDOWS = (
    (ReminderKind.H24, timedelta(hours=23), timedelta(hours=24)),
    (ReminderKind.H1, timedelta(minutes=30), timedelta(minutes=60)),
)

TYPE_BY_KIND = {
    ReminderKind.H24: NotificationType.SESSION_REMINDER_24H,
    ReminderKind.H1: NotificationType.SESSION_REMINDER_1H,
}


def _day(date_value: date | datetime) -> date:
    return date_value.date() if isinstance(date_value, datetime) else date_value


def slot_start(date_value: date | datetime, time_value: str) -> datetime | None:
    """The slot's start as naive Nepal wall-clock, or None if `time_value` is not HH:MM."""
    try:
        clock = datetime.strptime(time_value, "%H:%M").time()
    except (TypeError, ValueError):
        return None
    return datetime.combine(_day(date_value), clock)


def slot_key(date_value: date | datetime, time_value: str) -> str:
    return f"{_day(date_value)}T{time_value}"


def due_kind(start: datetime, now: datetime) -> ReminderKind | None:
    """The reminder whose window `now` falls in for a visit at `start`, if any.

    The windows do not overlap, so at most one kind is due at a time.
    """
    remaining = start - now
    for kind, longer, shorter in WINDOWS:
        if longer < remaining <= shorter:
            return kind
    return None


async def _purge_old_claims(db: Prisma, now: datetime) -> None:
    """Drop claims too old to matter, at most once an hour, so the table stays small."""
    global _last_purge
    if _last_purge is not None and now - _last_purge < PURGE_INTERVAL:
        return
    _last_purge = now
    try:
        cutoff = now.replace(tzinfo=NEPAL) - RETENTION
        await db.sessionreminder.delete_many(where={"createdAt": {"lt": cutoff}})
    except Exception:
        logger.exception("Reminder claim cleanup failed")


async def _existing_claims(
    db: Prisma, session_ids: list[str]
) -> set[tuple[str, str, str]]:
    """Claims already written for these visits, so a settled reminder costs no INSERT."""
    if not session_ids:
        return set()
    rows = await db.sessionreminder.find_many(
        where={"sessionId": {"in": session_ids}}
    )
    return {(row.sessionId, row.kind, row.slotKey) for row in rows}


async def _remind(db: Prisma, session, kind: ReminderKind) -> bool:
    """Claim and send one reminder. False when it was already claimed."""
    claim = {
        "sessionId": session.id,
        "kind": kind.value,
        "slotKey": slot_key(session.date, session.time),
    }
    try:
        await db.sessionreminder.create(data=claim)
    except UniqueViolationError:
        return False
    try:
        await notify_session_reminder(db, session.id, TYPE_BY_KIND[kind])
    except asyncio.CancelledError:
        # Shutting down mid-send: give the claim back so a later pass sends it.
        try:
            await asyncio.shield(db.sessionreminder.delete_many(where=claim))
        except Exception:
            logger.exception("Reminder claim release failed", extra=claim)
        raise
    return True


async def run_reminder_pass(db: Prisma, now: datetime | None = None) -> int:
    """Send every reminder that is due and not yet sent; return how many went out.

    One session's failure is logged and does not stop the rest. `now` is Nepal
    wall-clock and defaults to the current time.
    """
    now = now or nepal_now()
    today = datetime.combine(now.date(), time.min)

    # Nothing further than 24 hours away is due, so today and tomorrow cover it.
    candidates = await db.session.find_many(
        where={
            "status": "SCHEDULED",
            "date": {"gte": today, "lt": today + timedelta(days=2)},
        }
    )

    due = []
    for session in candidates:
        start = slot_start(session.date, session.time)
        kind = due_kind(start, now) if start else None
        if kind:
            due.append((session, kind))

    claimed = await _existing_claims(db, [session.id for session, _ in due])

    sent = 0
    for session, kind in due:
        try:
            key = (session.id, kind.value, slot_key(session.date, session.time))
            if key not in claimed and await _remind(db, session, kind):
                sent += 1
        except Exception:
            logger.exception("Reminder failed", extra={"sessionId": session.id})

    await _purge_old_claims(db, now)
    return sent
