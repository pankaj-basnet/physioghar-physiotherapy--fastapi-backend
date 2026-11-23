import calendar
import json
from datetime import datetime, date, timedelta

from prisma import Prisma
from prisma.enums import Role

from app.clock import nepal_now, slot_is_past
from app.services.notification_events import notify_session_cancelled
from app.services.session_lifecycle import after_status_change, record_who_cancelled

DEFAULT_WORKING_HOURS = {
    "start": "09:00",
    "end": "18:00",
    "slotInterval": 60,
    "sessionDuration": 60,
    "breakDuration": 0,
    "daysOfWeek": ["Mon", "Tue", "Wed", "Thu", "Fri"],
}


def _time_to_minutes(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


def _session_period(time: str) -> str:
    mins = _time_to_minutes(time)
    if mins < 720:
        return "Morning"
    if mins < 1020:
        return "Afternoon"
    return "Evening"


def _generate_slots(
    start: str, end: str, interval: int = 120, duration: int | None = None
) -> list[str]:
    """The canonical grid: `start`, then `+interval`, while the session fits.

    `interval` is the session + break cadence; `duration` is the session length
    that must end by `end`. They are separate so a trailing break that would
    overrun the working day is fine — only the session has to fit. When
    `duration` is omitted the full interval must fit (legacy callers).

    The read paths and `_generate_time_slots` must all use this one rule: a
    time that appears in the grid but has no stored row reads as `open`, so the
    two drifting apart makes the calendar invent (or hide) slots.
    """
    s, e = _time_to_minutes(start), _time_to_minutes(end)
    if interval <= 0:
        return []
    span = interval if duration is None else duration
    out: list[str] = []
    m = s
    while m + span <= e:
        out.append(f"{m // 60:02d}:{m % 60:02d}")
        m += interval
    return out


def _parse_int_list(raw) -> list[int]:
    if isinstance(raw, list):
        return [int(x) for x in raw]
    if isinstance(raw, str):
        return [int(x) for x in json.loads(raw)]
    return []


def _parse_str_list(raw) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str):
        return [str(x) for x in json.loads(raw)]
    return []


#: Sessions that do not occupy their time: a cancelled visit, and a gateway
#: hold not yet paid for (holds never lock a slot -- see is_slot_booked).
#: The calendars used to show these as "booked", so a cancelled visit's time
#: stayed unbookable on every screen though the server would accept it.
NOT_HOLDING_A_SLOT = ["CANCELLED", "PENDING_HOLD"]


def _slot_key(date_str: str, time: str) -> str:
    return f"{date_str}_{time}"


def _is_past(date_str: str, time: str) -> bool:
    # Nepal time, not the server's: see app/clock.py.
    return slot_is_past(date_str, time)


def _session_day_where(day: date) -> dict:
    """Session.date is a DateTime; match the whole calendar day, not midnight."""
    start = datetime.combine(day, datetime.min.time())
    return {"gte": start, "lt": start + timedelta(days=1)}


async def _upsert_slot(
    db: Prisma,
    therapist_id: str,
    date_str: str,
    time: str,
    status: str,
    *,
    manually_opened: bool = False,
):
    existing = await db.availabilityslot.find_first(
        where={"therapistId": therapist_id, "date": date_str, "time": time}
    )
    if existing:
        await db.availabilityslot.update(
            where={"id": existing.id},
            data={"status": status, "manuallyOpened": manually_opened},
        )
    else:
        await db.availabilityslot.create(
            data={
                "therapistId": therapist_id,
                "date": date_str,
                "time": time,
                "status": status,
                "manuallyOpened": manually_opened,
            }
        )


async def _working_times(db: Prisma, therapist_id: str) -> list[str]:
    """The therapist's synthesised grid times, from their working hours."""
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    user_id = therapist.userId if therapist and hasattr(therapist, "userId") else therapist_id
    wh = await _get_wh(db, user_id)
    return _slot_times(wh)


async def _find_slot(db: Prisma, therapist_id: str, date_str: str, time: str):
    return await db.availabilityslot.find_first(
        where={"therapistId": therapist_id, "date": date_str, "time": time}
    )


OLD_DEFAULTS = {"start": "08:00", "end": "18:00", "slotInterval": 120}


def _wh_from_row(row) -> dict:
    """Working hours for a stored Setting row (or None), without writing.

    Split out of `_get_wh` so read-only callers — the bulk slot read, which
    answers for many therapists at once — can resolve working hours from rows
    they already fetched in one query, and without the legacy-defaults
    write-back that `_get_wh` performs.
    """
    if not row:
        return DEFAULT_WORKING_HOURS.copy()
    stored = json.loads(row.jsonValue)
    if (
        stored.get("start") == OLD_DEFAULTS["start"]
        and stored.get("slotInterval") == OLD_DEFAULTS["slotInterval"]
    ):
        return {**DEFAULT_WORKING_HOURS}
    return {**DEFAULT_WORKING_HOURS, **stored}


def _slot_times(wh: dict) -> list[str]:
    """The synthesised grid's times for one therapist's working hours."""
    session = wh.get("sessionDuration", 60)
    return _generate_slots(
        wh["start"], wh["end"], session + wh.get("breakDuration", 0), session
    )


async def _get_wh(db: Prisma, user_id: str) -> dict:
    row = await db.setting.find_unique(where={"key": f"wh_{user_id}"})
    if row:
        stored = json.loads(row.jsonValue)
        if stored.get("start") == OLD_DEFAULTS["start"] and stored.get("slotInterval") == OLD_DEFAULTS["slotInterval"]:
            merged = {**DEFAULT_WORKING_HOURS}
            await _save_wh(db, user_id, merged)
            return merged
        return {**DEFAULT_WORKING_HOURS, **stored}
    return DEFAULT_WORKING_HOURS.copy()


async def _save_wh(db: Prisma, user_id: str, data: dict) -> dict:
    from datetime import datetime, timezone

    await db.setting.upsert(
        where={"key": f"wh_{user_id}"},
        data={
            "create": {"key": f"wh_{user_id}", "jsonValue": json.dumps(data), "updatedAt": datetime.now(timezone.utc)},
            "update": {"jsonValue": json.dumps(data), "updatedAt": datetime.now(timezone.utc)},
        },
    )
    return data


# ─── SERVICE FUNCTIONS ───


async def get_working_hours(db: Prisma, user_id: str) -> dict:
    return await _get_wh(db, user_id)


async def update_working_hours(db: Prisma, user_id: str, data: dict) -> dict:
    return await _save_wh(db, user_id, data)


async def get_monthly_availability(
    db: Prisma, therapist_id: str, month: int, year: int
) -> dict:
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    user_id = therapist.userId if therapist and hasattr(therapist, "userId") else therapist_id
    wh = await _get_wh(db, user_id)
    times = _generate_slots(
        wh["start"],
        wh["end"],
        wh.get("sessionDuration", 60) + wh.get("breakDuration", 0),
        wh.get("sessionDuration", 60),
    )
    days_in_month = calendar.monthrange(year, month)[1]

    rows = await db.availabilityslot.find_many(
        where={"therapistId": therapist_id, "date": {"contains": f"{year}-{month:02d}"}}
    )
    slot_map = {_slot_key(r.date, r.time): r for r in rows}

    month_end = datetime(year, month + 1, 1) if month < 12 else datetime(year + 1, 1, 1)
    sessions = await db.session.find_many(
        where={
            "therapistId": therapist_id,
            "date": {"gte": datetime(year, month, 1), "lt": month_end},
            "status": {"notIn": NOT_HOLDING_A_SLOT},
        },
        include={"patient": True},
    )
    session_map = {_slot_key(s.date.strftime("%Y-%m-%d"), s.time): s for s in sessions}

    slots = []
    for d in range(1, days_in_month + 1):
        dk = f"{year}-{month:02d}-{d:02d}"
        for t in times:
            key = _slot_key(dk, t)
            sess = session_map.get(key)
            if sess:
                patient = getattr(sess, "patient", None)
                slots.append({
                    "date": dk, "time": t, "status": "booked",
                    "patientName": patient.name if patient else "",
                    "patientPhone": patient.phone if patient else "",
                    "sessionType": _session_period(t),
                    "fee": sess.fee, "sessionId": sess.id,
                })
            else:
                row = slot_map.get(key)
                slots.append({
                    "date": dk, "time": t,
                    "status": row.status if row else "open",
                    "sessionType": _session_period(t),
                })

    return {"month": f"{year}-{month:02d}", "year": year, "slots": slots}


async def set_slot_status(db: Prisma, therapist_id: str, data: dict) -> None:
    if data["status"] == "booked":
        return
    # A time that has gone cannot be opened or closed; the write used to
    # "succeed" while the slot kept reading past.
    if _is_past(data["date"], data["time"]):
        return
    # An explicit reopen is a manual override: it must win over a block rule
    # that covers the same slot, otherwise the slot would read `off` again.
    await _upsert_slot(
        db,
        therapist_id,
        data["date"],
        data["time"],
        data["status"],
        manually_opened=data["status"] == "open",
    )


async def bulk_update_slots(db: Prisma, therapist_id: str, slots: list[dict]) -> int:
    count = 0
    for s in slots:
        if s["status"] == "booked" or _is_past(s["date"], s["time"]):
            continue
        await _upsert_slot(
            db,
            therapist_id,
            s["date"],
            s["time"],
            s["status"],
            manually_opened=s["status"] == "open",
        )
        count += 1
    return count


async def apply_recurring_pattern(db: Prisma, therapist_id: str, data: dict) -> dict:
    days = data["days"]
    sessions_list = data["sessions"]
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    user_id = therapist.userId if therapist and hasattr(therapist, "userId") else therapist_id
    wh = await _get_wh(db, user_id)
    now = nepal_now()
    year, month = now.year, now.month
    days_in_month = calendar.monthrange(year, month)[1]
    times = _generate_slots(
        wh["start"],
        wh["end"],
        wh.get("sessionDuration", 60) + wh.get("breakDuration", 0),
        wh.get("sessionDuration", 60),
    )

    pattern = await db.recurringpattern.create(
        data={"therapistId": therapist_id, "days": json.dumps(days), "sessions": json.dumps(sessions_list)}
    )

    count = skipped = 0
    for d in range(1, days_in_month + 1):
        dt = date(year, month, d)
        if dt.isoweekday() % 7 not in days:
            continue
        dk = f"{year}-{month:02d}-{d:02d}"
        for t in times:
            if _session_period(t) not in sessions_list:
                continue
            if _is_past(dk, t):
                skipped += 1
                continue
            existing = await _find_slot(db, therapist_id, dk, t)
            if existing and existing.status == "booked":
                continue
            await _upsert_slot(db, therapist_id, dk, t, "open")
            count += 1

    return {"affected": count, "skippedPast": skipped, "patternId": pattern.id}


async def get_recurring_patterns(db: Prisma, therapist_id: str) -> list[dict]:
    rows = await db.recurringpattern.find_many(
        where={"therapistId": therapist_id}, order={"createdAt": "desc"}
    )
    return [
        {
            "id": r.id, "therapistId": r.therapistId,
            "days": _parse_int_list(r.days), "sessions": _parse_str_list(r.sessions),
            "isActive": r.isActive, "createdAt": r.createdAt.isoformat(),
        }
        for r in rows
    ]


async def delete_recurring_pattern(db: Prisma, therapist_id: str, pattern_id: str) -> None:
    row = await db.recurringpattern.find_unique(where={"id": pattern_id})
    if not row or row.therapistId != therapist_id:
        return
    await db.recurringpattern.delete(where={"id": pattern_id})


async def toggle_recurring_pattern(
    db: Prisma, therapist_id: str, pattern_id: str, is_active: bool
) -> None:
    row = await db.recurringpattern.find_unique(where={"id": pattern_id})
    if not row or row.therapistId != therapist_id:
        return
    await db.recurringpattern.update(where={"id": pattern_id}, data={"isActive": is_active})


async def apply_schedule(db: Prisma, user_id: str, data: dict) -> dict:
    wh = await _get_wh(db, user_id)
    times = _generate_slots(
        wh["start"],
        wh["end"],
        wh.get("sessionDuration", 60) + wh.get("breakDuration", 0),
        wh.get("sessionDuration", 60),
    )
    recurrence = data.get("recurrence", "weekly")
    date_from = data.get("dateFrom")
    date_to = data.get("dateTo")

    therapist = await db.therapist.find_unique(where={"userId": user_id})
    if not therapist:
        return {"opened": 0, "skippedBooked": 0, "skippedPast": 0, "from": "", "to": ""}
    therapist_id = therapist.id

    now = nepal_now()

    if recurrence == "weekly":
        start_d = now.date()
        end_d = start_d + timedelta(days=6)
    elif recurrence == "monthly":
        start_d = now.date().replace(day=1)
        next_m = (start_d.month % 12) + 1
        next_y = start_d.year + (1 if next_m == 1 else 0)
        end_d = date(next_y, next_m, 1) - timedelta(days=1)
    elif recurrence == "yearly":
        start_d = now.date().replace(month=1, day=1)
        end_d = date(start_d.year, 12, 31)
    elif recurrence == "range" and date_from and date_to:
        start_d = date.fromisoformat(date_from)
        end_d = date.fromisoformat(date_to)
    else:
        start_d = now.date()
        end_d = start_d + timedelta(days=6)

    opened = skipped_booked = skipped_past = 0
    current = start_d
    while current <= end_d:
        dk = current.strftime("%Y-%m-%d")
        for t in times:
            if _is_past(dk, t):
                skipped_past += 1
                continue
            existing = await _find_slot(db, therapist_id, dk, t)
            if existing and existing.status == "booked":
                skipped_booked += 1
                continue
            await _upsert_slot(db, therapist_id, dk, t, "open")
            opened += 1
        current += timedelta(days=1)

    return {
        "opened": opened,
        "skippedBooked": skipped_booked,
        "skippedPast": skipped_past,
        "from": start_d.isoformat(),
        "to": end_d.isoformat(),
    }


async def open_full_month(db: Prisma, therapist_id: str, data: dict) -> dict:
    year, month = data["year"], data["month"]
    days, sessions_list = data["days"], data["sessions"]
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    user_id = therapist.userId if therapist and hasattr(therapist, "userId") else therapist_id
    wh = await _get_wh(db, user_id)
    times = _generate_slots(
        wh["start"],
        wh["end"],
        wh.get("sessionDuration", 60) + wh.get("breakDuration", 0),
        wh.get("sessionDuration", 60),
    )
    days_in_month = calendar.monthrange(year, month)[1]

    opened = skipped_booked = skipped_past = 0
    for d in range(1, days_in_month + 1):
        dt = date(year, month, d)
        if dt.isoweekday() % 7 not in days:
            continue
        dk = f"{year}-{month:02d}-{d:02d}"
        for t in times:
            if _session_period(t) not in sessions_list:
                continue
            if _is_past(dk, t):
                skipped_past += 1
                continue
            existing = await _find_slot(db, therapist_id, dk, t)
            if existing and existing.status == "booked":
                skipped_booked += 1
                continue
            await _upsert_slot(db, therapist_id, dk, t, "open")
            opened += 1

    return {"opened": opened, "skippedBooked": skipped_booked, "skippedPast": skipped_past}


async def block_date(db: Prisma, therapist_id: str, data: dict) -> dict:
    date_str = data["date"]
    sessions_filter = data.get("sessions")
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    user_id = therapist.userId if therapist and hasattr(therapist, "userId") else therapist_id
    wh = await _get_wh(db, user_id)
    times = _generate_slots(
        wh["start"],
        wh["end"],
        wh.get("sessionDuration", 60) + wh.get("breakDuration", 0),
        wh.get("sessionDuration", 60),
    )
    blocked = 0

    for t in times:
        if sessions_filter and _session_period(t) not in sessions_filter:
            continue
        existing = await _find_slot(db, therapist_id, date_str, t)
        if existing and existing.status == "booked":
            continue
        await _upsert_slot(db, therapist_id, date_str, t, "off")
        blocked += 1

    return {"blocked": blocked}


# ─── DAY-OF-WEEK HELPERS ───

_DOW_MAP = {"Sun": 0, "Mon": 1, "Tue": 2, "Wed": 3, "Thu": 4, "Fri": 5, "Sat": 6}

_DOW_NAMES = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"]

_PARTS_HOURS = {
    "morning": (6, 12),
    "afternoon": (12, 17),
    "evening": (17, 22),
}


def _generate_time_slots(start: str, end: str, session_dur: int, break_dur: int) -> list[str]:
    return _generate_slots(start, end, session_dur + break_dur, session_dur)


def _slot_in_parts(time_str: str, parts: list[str]) -> bool:
    if "full" in parts:
        return True
    hour = _time_to_minutes(time_str) // 60
    for part in parts:
        bounds = _PARTS_HOURS.get(part)
        if bounds and bounds[0] <= hour < bounds[1]:
            return True
    return False


def _parse_json_list(raw) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str):
        return [str(x) for x in json.loads(raw)]
    return []


# ─── BLOCK MATCHING ───
#
# A block (approved leave, a blocked range) is a *rule*, not a set of rows:
# a span of dates, optionally narrowed to certain weekdays and parts of the
# day. `block_range` stamps `off` onto the AvailabilitySlot rows that exist
# when it runs, which leaves a therapist who never edited their calendar with
# nothing to stamp — and the synthesised grid then reads `open` straight
# through their leave. So the same rule has to be re-applied at read time,
# against every slot the grid synthesises.


class _BlockRule:
    """One AvailabilityBlock reduced to the question "does this cover a slot?".

    Matching mirrors `block_range` exactly: an empty `daysOfWeek` means every
    day in the span and an empty `partsOfDay` means the whole day, because
    that is what `block_range` writes `off` for.
    """

    __slots__ = ("date_from", "date_to", "dows", "parts")

    def __init__(self, row):
        self.date_from = row.dateFrom
        self.date_to = row.dateTo or row.dateFrom
        self.dows = _parse_json_list(row.daysOfWeek)
        self.parts = _parse_json_list(row.partsOfDay)

    def covers_date(self, date_str: str, dow_name: str) -> bool:
        if not (self.date_from <= date_str <= self.date_to):
            return False
        return not self.dows or dow_name in self.dows

    def covers_time(self, time_str: str) -> bool:
        return not self.parts or _slot_in_parts(time_str, self.parts)


def _block_rules(block_rows) -> list[_BlockRule]:
    return [_BlockRule(r) for r in block_rows]


def _blocked_times(rules: list[_BlockRule], date_str: str, dow_name: str, times: list[str]) -> set[str]:
    """Which of `times` any rule blacks out on this date."""
    blocked: set[str] = set()
    for rule in rules:
        if not rule.covers_date(date_str, dow_name):
            continue
        if not rule.parts:
            return set(times)
        for t in times:
            if t not in blocked and rule.covers_time(t):
                blocked.add(t)
    return blocked


def _blocks_where(therapist_filter: dict, date_from: str, date_to: str) -> dict:
    """Blocks whose span overlaps [date_from, date_to]."""
    return {
        **therapist_filter,
        "dateFrom": {"lte": date_to},
        "dateTo": {"gte": date_from},
    }


def _block_payload(b) -> dict:
    return {
        "id": b.id,
        "dateFrom": b.dateFrom,
        "dateTo": b.dateTo,
        "daysOfWeek": _parse_json_list(b.daysOfWeek),
        "partsOfDay": _parse_json_list(b.partsOfDay),
        "reason": b.reason,
        "notify": b.notify,
        "createdAt": b.createdAt.isoformat(),
    }


def _synthesise_day(
    date_str: str,
    times: list[str],
    slot_map: dict,
    session_map: dict,
    blocked: set[str],
    *,
    with_session_details: bool,
) -> list[dict]:
    """One day of the grid: working hours, with rows, sessions and blocks laid over.

    Precedence is booked > manually-opened > off > stored row > open. A booked
    slot is never turned `off` by a block, matching `block_range`, which reports
    a clashing session as a cancellation to confirm rather than silently closing
    it. A row the therapist explicitly reopened (`manuallyOpened`) is the one
    thing that beats a block rule, so unblocking survives the read-time overlay.
    """
    out: list[dict] = []
    for t in times:
        key = _slot_key(date_str, t)
        sess = session_map.get(key)
        row = slot_map.get(key)
        if sess:
            if with_session_details:
                patient = getattr(sess, "patient", None)
                out.append({
                    "date": date_str,
                    "time": t,
                    "status": "booked",
                    "patientName": patient.name if patient else "",
                    "patientPhone": patient.phone if patient else "",
                    "sessionType": _session_period(t),
                    "fee": sess.fee,
                    "sessionId": sess.id,
                })
            else:
                out.append({"date": date_str, "time": t, "status": "booked"})
            continue
        manually_opened = (
            row is not None
            and row.status == "open"
            and getattr(row, "manuallyOpened", False)
        )
        if row is not None and row.status == "booked":
            status = "booked"
        elif manually_opened:
            status = "open"
        elif t in blocked:
            status = "off"
        else:
            status = row.status if row else "open"
        # A time that has already started cannot be booked, so it is not
        # offered as open. It used to be: this evening's list still showed
        # this morning as free, and the booking went through.
        if status == "open" and _is_past(date_str, t):
            status = "past"
        if with_session_details:
            out.append({
                "date": date_str,
                "time": t,
                "status": status,
                "sessionType": _session_period(t),
            })
        else:
            out.append({"date": date_str, "time": t, "status": status})
    return out


# ─── SERVICE FUNCTIONS ───


async def generate_availability(db: Prisma, therapist_id: str, data: dict) -> dict:
    date_from = date.fromisoformat(data["dateFrom"])
    date_to = date.fromisoformat(data["dateTo"]) if data.get("dateTo") else date_from + timedelta(days=365)
    selected_dows = {_DOW_MAP[d] for d in data["daysOfWeek"] if d in _DOW_MAP}
    times = _generate_time_slots(data["startTime"], data["endTime"], data["sessionDuration"], data["breakDuration"])

    # One read for the whole range, then a handful of batched writes. The old
    # shape did a find + upsert per day-slot (~6,600 round-trips for a year of
    # "ongoing"), which was slow enough to time the request out.
    existing_rows = await db.availabilityslot.find_many(
        where={
            "therapistId": therapist_id,
            "date": {"gte": date_from.isoformat(), "lte": date_to.isoformat()},
        }
    )
    existing = {_slot_key(r.date, r.time): r for r in existing_rows}

    to_create: list[dict] = []
    open_ids: list[str] = []
    off_ids: list[str] = []
    opened = offed = 0
    current = date_from
    while current <= date_to:
        dk = current.strftime("%Y-%m-%d")
        desired = "open" if current.isoweekday() % 7 in selected_dows else "off"
        for t in times:
            if _is_past(dk, t):
                continue
            row = existing.get(_slot_key(dk, t))
            if row is not None and row.status == "booked":
                continue
            if desired == "open":
                opened += 1
            else:
                offed += 1
            if row is None:
                to_create.append({
                    "therapistId": therapist_id,
                    "date": dk,
                    "time": t,
                    "status": desired,
                })
            elif row.status != desired or getattr(row, "manuallyOpened", False):
                (open_ids if desired == "open" else off_ids).append(row.id)
        current += timedelta(days=1)

    if to_create:
        await db.availabilityslot.create_many(data=to_create)
    if open_ids:
        await db.availabilityslot.update_many(
            where={"id": {"in": open_ids}},
            data={"status": "open", "manuallyOpened": False},
        )
    if off_ids:
        await db.availabilityslot.update_many(
            where={"id": {"in": off_ids}},
            data={"status": "off", "manuallyOpened": False},
        )

    wh_data = {
        "start": data["startTime"],
        "end": data["endTime"],
        "slotInterval": data["sessionDuration"],
        "sessionDuration": data["sessionDuration"],
        "breakDuration": data["breakDuration"],
        "daysOfWeek": data.get("daysOfWeek", []),
    }
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    user_id = therapist.userId if therapist and hasattr(therapist, "userId") else therapist_id
    await _save_wh(db, user_id, wh_data)

    return {"updated": opened + offed}


async def block_range(
    db: Prisma,
    therapist_id: str,
    data: dict,
    *,
    cancel_booked_sessions: bool = False,
) -> dict:
    date_from = date.fromisoformat(data["dateFrom"])
    raw_date_to = data.get("dateTo")
    date_to = date.fromisoformat(raw_date_to) if raw_date_to else date_from
    raw_dows = data.get("daysOfWeek", [])
    selected_dows = {_DOW_MAP[d] for d in raw_dows if d in _DOW_MAP}
    parts = data.get("partsOfDay", [])

    block = await db.availabilityblock.create(
        data={
            "therapistId": therapist_id,
            "dateFrom": data["dateFrom"],
            "dateTo": raw_date_to if raw_date_to else data["dateFrom"],
            "daysOfWeek": json.dumps(raw_dows),
            "partsOfDay": json.dumps(parts),
            "reason": data.get("reason", ""),
            "notify": data.get("notify", False),
        }
    )

    blocked = 0
    cancelled_count = 0
    affected_patients: list[str] = []
    current = date_from
    match_all_dows = len(selected_dows) == 0
    match_all_parts = len(parts) == 0

    while current <= date_to:
        if match_all_dows or (current.isoweekday() % 7 in selected_dows):
            dk = current.strftime("%Y-%m-%d")
            rows = await db.availabilityslot.find_many(
                where={"therapistId": therapist_id, "date": dk}
            )
            cancelled_times: set[str] = set()
            if cancel_booked_sessions:
                sessions = await db.session.find_many(
                    where={
                        "therapistId": therapist_id,
                        "date": _session_day_where(current),
                        "status": {"in": ["SCHEDULED", "IN_PROGRESS"]},
                    },
                    include={"patient": True},
                )
                for sess in sessions:
                    if (
                        sess.status != "SCHEDULED"
                        or _is_past(dk, sess.time)
                        or (not match_all_parts and not _slot_in_parts(sess.time, parts))
                    ):
                        continue
                    changed = await db.session.update_many(
                        where={"id": sess.id, "status": "SCHEDULED"},
                        data={"status": "CANCELLED"},
                    )
                    count = getattr(changed, "count", changed)
                    if not count:
                        continue

                    cancelled_times.add(sess.time)
                    patient = getattr(sess, "patient", None)
                    if patient and patient.name not in affected_patients:
                        affected_patients.append(patient.name)
                    cancelled_count += 1
                    await record_who_cancelled(db, sess.id, Role.THERAPIST)
                    await notify_session_cancelled(
                        db, sess.id, reason="therapist_leave"
                    )
                    await after_status_change(db, sess.id, "CANCELLED")

            for row in rows:
                if not match_all_parts and not _slot_in_parts(row.time, parts):
                    continue
                if row.status == "booked":
                    if cancel_booked_sessions and row.time in cancelled_times:
                        await db.availabilityslot.update(
                            where={"id": row.id},
                            data={"status": "off", "manuallyOpened": False},
                        )
                    elif not cancel_booked_sessions:
                        sess = await db.session.find_first(
                            where={
                                "therapistId": therapist_id,
                                "date": _session_day_where(current),
                                "time": row.time,
                            },
                            include={"patient": True},
                        )
                        if sess:
                            patient = getattr(sess, "patient", None)
                            if patient and patient.name not in affected_patients:
                                affected_patients.append(patient.name)
                            cancelled_count += 1
                    continue
                if _is_past(dk, row.time):
                    continue
                await _upsert_slot(db, therapist_id, dk, row.time, "off")
                blocked += 1
        current += timedelta(days=1)

    block_type = data.get("blockType", "range")
    await db.auditlogentry.create(
        data={
            "therapistId": therapist_id,
            "date": data["dateFrom"],
            "reason": data["reason"],
            "scope": block_type,
            "source": "block_range",
            "blockId": block.id,
        }
    )

    return {
        "blocked": blocked,
        "cancelledCount": cancelled_count,
        "affectedPatients": affected_patients,
    }


async def unblock_item(db: Prisma, therapist_id: str, date_str: str, time: str | None = None) -> dict:
    """Reopen a slot, or a whole day, *without* touching the block rules.

    A block is a rule, not rows: it is re-applied on every read, so reopening a
    stored row is not enough — the row is laid over by the block again. Each
    reopened slot is instead stamped `manuallyOpened`, which the read lets win
    over the rule. That keeps the rest of a multi-day block intact and works
    for a rule that only ever existed as a rule (no stored rows to stamp).

    Deleting a block outright is `delete_audit_entry`, i.e. the audit log's
    "Undo" — a different intent from reopening one day in the calendar.
    """
    if time:
        if not _is_past(date_str, time):
            await _upsert_slot(
                db, therapist_id, date_str, time, "open", manually_opened=True
            )
        return {"success": True}

    for t in await _working_times(db, therapist_id):
        if _is_past(date_str, t):
            continue
        await _upsert_slot(db, therapist_id, date_str, t, "open", manually_opened=True)
    return {"success": True}


async def _reopen_block_slots(db: Prisma, therapist_id: str, block) -> None:
    """Open back the slots a block rule turned off, in a fixed number of queries."""
    date_from = block.dateFrom
    date_to = block.dateTo or block.dateFrom
    dows = _parse_json_list(block.daysOfWeek)
    parts = _parse_json_list(block.partsOfDay)

    rows = await db.availabilityslot.find_many(
        where={
            "therapistId": therapist_id,
            "date": {"gte": date_from, "lte": date_to},
            "status": "off",
        }
    )
    reopen_ids: list[str] = []
    for row in rows:
        if _is_past(row.date, row.time):
            continue
        d = date.fromisoformat(row.date)
        if dows and _DOW_NAMES[d.isoweekday() % 7] not in dows:
            continue
        if parts and not _slot_in_parts(row.time, parts):
            continue
        reopen_ids.append(row.id)
    if reopen_ids:
        await db.availabilityslot.update_many(
            where={"id": {"in": reopen_ids}},
            data={"status": "open", "manuallyOpened": False},
        )


async def get_slots_for_range(db: Prisma, therapist_id: str, date_from: str, date_to: str) -> dict:
    d_from = date.fromisoformat(date_from)
    d_to = date.fromisoformat(date_to)

    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    user_id = therapist.userId if therapist and hasattr(therapist, "userId") else therapist_id
    wh = await _get_wh(db, user_id)
    times = _slot_times(wh)

    slot_rows = await db.availabilityslot.find_many(
        where={
            "therapistId": therapist_id,
            "date": {"gte": date_from, "lte": date_to},
        }
    )
    slot_map = {_slot_key(r.date, r.time): r for r in slot_rows}

    sessions = await db.session.find_many(
        where={
            "therapistId": therapist_id,
            "date": {
                "gte": datetime.combine(d_from, datetime.min.time()),
                "lte": datetime.combine(d_to, datetime.max.time()),
            },
            "status": {"notIn": NOT_HOLDING_A_SLOT},
        },
        include={"patient": True},
    )
    session_map = {_slot_key(s.date.strftime("%Y-%m-%d"), s.time): s for s in sessions}

    block_rows = await db.availabilityblock.find_many(
        where=_blocks_where({"therapistId": therapist_id}, date_from, date_to)
    )
    rules = _block_rules(block_rows)

    slots: list[dict] = []
    current = d_from
    while current <= d_to:
        dk = current.strftime("%Y-%m-%d")
        dow = _DOW_NAMES[current.isoweekday() % 7]
        slots.extend(
            _synthesise_day(
                dk,
                times,
                slot_map,
                session_map,
                _blocked_times(rules, dk, dow, times),
                with_session_details=True,
            )
        )
        current += timedelta(days=1)

    # `blocks` stays alongside the slots even though they are now folded in:
    # the therapist's own calendar (pv-core-web `useManageAvailability`) reads
    # it to draw the block bands and to label a day with its leave reason,
    # which the per-slot `off` cannot carry.
    blocks = [_block_payload(b) for b in block_rows]

    return {"slots": slots, "blocks": blocks}


# ─── BULK SLOT READ ───

#: Most therapists one bulk call may ask about. Sized for a full page of
#: `GET /therapists` (default limit 100, max 200) being asked in two or three
#: calls rather than one unbounded one, and to keep the query string well
#: inside every proxy's URL limit.
MAX_BULK_THERAPISTS = 50

#: Longest window one bulk call may ask for. Discovery's horizon is 14 days;
#: a month is generous headroom, and the cap is what stops a single request
#: synthesising a year of grid for fifty calendars.
MAX_BULK_WINDOW_DAYS = 31

#: Slot statuses a caller may ask for. `open` alone is the default because it
#: is the only one discovery acts on, and it is what keeps the payload small.
BULK_SLOT_STATUSES = ("open", "booked", "off")


class BulkSlotRangeError(ValueError):
    """A bulk request the service will not answer (bad window, too many ids)."""


def _validate_bulk_request(therapist_ids: list[str], date_from: str, date_to: str) -> tuple[date, date]:
    try:
        d_from = date.fromisoformat(date_from)
        d_to = date.fromisoformat(date_to)
    except ValueError:
        raise BulkSlotRangeError("from_date and to_date must be YYYY-MM-DD")
    if d_to < d_from:
        raise BulkSlotRangeError("to_date must not be before from_date")
    span = (d_to - d_from).days + 1
    if span > MAX_BULK_WINDOW_DAYS:
        raise BulkSlotRangeError(
            f"window must not exceed {MAX_BULK_WINDOW_DAYS} days (asked for {span})"
        )
    if len(therapist_ids) > MAX_BULK_THERAPISTS:
        raise BulkSlotRangeError(
            f"at most {MAX_BULK_THERAPISTS} therapist_ids per request "
            f"(asked for {len(therapist_ids)})"
        )
    return d_from, d_to


def _dedupe(ids: list[str]) -> list[str]:
    """Caller order, first occurrence wins — the client keys a map by it."""
    seen: set[str] = set()
    out: list[str] = []
    for i in ids:
        if i and i not in seen:
            seen.add(i)
            out.append(i)
    return out


async def get_bulk_slots_for_range(
    db: Prisma,
    therapist_ids: list[str],
    date_from: str,
    date_to: str,
    *,
    statuses: list[str] | None = None,
    include_slots: bool = True,
) -> dict:
    """The slot grid for many therapists over one window, in a fixed number of queries.

    The per-therapist endpoints answer the singular question; discovery asks
    the plural one ("who is free on Thursday afternoon?") and had to fan out
    one request per therapist to do it. This answers it once: six queries
    whatever the number of therapists, against the same synthesis
    `get_slots_for_range` uses — so a therapist reads the same here as on
    their own profile, blocks included.

    An id that cannot be answered goes to `unavailable` with a reason rather
    than failing the call, because "we could not check" and "they are busy"
    have to stay distinguishable for the caller.
    """
    ids = _dedupe(therapist_ids)
    d_from, d_to = _validate_bulk_request(ids, date_from, date_to)

    wanted = set(statuses) if statuses else {"open"}
    empty = {
        "fromDate": date_from,
        "toDate": date_to,
        "therapists": [],
        "unavailable": [],
    }
    if not ids:
        return empty

    therapist_rows = await db.therapist.find_many(where={"id": {"in": ids}})
    by_id = {t.id: t for t in therapist_rows}

    user_ids = [t.userId for t in therapist_rows if getattr(t, "userId", None)]
    user_rows = (
        await db.user.find_many(where={"id": {"in": user_ids}}) if user_ids else []
    )
    approved_users = {u.id for u in user_rows if u.status == "APPROVED"}

    answerable: list[str] = []
    unavailable: list[dict] = []
    for tid in ids:
        therapist = by_id.get(tid)
        # An unverified therapist's calendar is hidden the same way their
        # profile is (`GET /therapists/{id}` 404s for one), and reported the
        # same way as a missing id so the response discloses nothing about
        # which ids exist.
        if not therapist or therapist.userId not in approved_users:
            unavailable.append({"therapistId": tid, "reason": "not_found"})
        elif getattr(therapist, "listingType", "BOOKABLE") == "INFO_ONLY":
            # A directory entry publishes no slots at all — saying so is a
            # real answer, not a failure to look.
            unavailable.append({"therapistId": tid, "reason": "not_bookable"})
        else:
            answerable.append(tid)

    if not answerable:
        return {**empty, "unavailable": unavailable}

    setting_keys = [f"wh_{by_id[tid].userId}" for tid in answerable]
    setting_rows = await db.setting.find_many(where={"key": {"in": setting_keys}})
    settings_by_key = {r.key: r for r in setting_rows}

    slot_rows = await db.availabilityslot.find_many(
        where={
            "therapistId": {"in": answerable},
            "date": {"gte": date_from, "lte": date_to},
        }
    )
    slots_by_therapist: dict[str, dict] = {}
    for r in slot_rows:
        slots_by_therapist.setdefault(r.therapistId, {})[_slot_key(r.date, r.time)] = r

    # No `include={"patient": True}`: a bulk read is discovery's, and the
    # other patients' names and phone numbers that the single-therapist
    # response carries have no business in it.
    session_rows = await db.session.find_many(
        where={
            "therapistId": {"in": answerable},
            "date": {
                "gte": datetime.combine(d_from, datetime.min.time()),
                "lte": datetime.combine(d_to, datetime.max.time()),
            },
            "status": {"notIn": NOT_HOLDING_A_SLOT},
        }
    )
    sessions_by_therapist: dict[str, dict] = {}
    for s in session_rows:
        sessions_by_therapist.setdefault(s.therapistId, {})[
            _slot_key(s.date.strftime("%Y-%m-%d"), s.time)
        ] = s

    block_rows = await db.availabilityblock.find_many(
        where=_blocks_where({"therapistId": {"in": answerable}}, date_from, date_to)
    )
    blocks_by_therapist: dict[str, list] = {}
    for b in block_rows:
        blocks_by_therapist.setdefault(b.therapistId, []).append(b)

    results: list[dict] = []
    for tid in answerable:
        therapist = by_id[tid]
        wh = _wh_from_row(settings_by_key.get(f"wh_{therapist.userId}"))
        times = _slot_times(wh)
        slot_map = slots_by_therapist.get(tid, {})
        session_map = sessions_by_therapist.get(tid, {})
        rules = _block_rules(blocks_by_therapist.get(tid, []))

        kept: list[dict] = []
        open_count = 0
        next_free: dict | None = None
        current = d_from
        while current <= d_to:
            dk = current.strftime("%Y-%m-%d")
            dow = _DOW_NAMES[current.isoweekday() % 7]
            day = _synthesise_day(
                dk,
                times,
                slot_map,
                session_map,
                _blocked_times(rules, dk, dow, times),
                with_session_details=False,
            )
            for slot in day:
                if slot["status"] == "open":
                    open_count += 1
                    if next_free is None and not _is_past(dk, slot["time"]):
                        next_free = {"date": dk, "time": slot["time"]}
                if include_slots and slot["status"] in wanted:
                    kept.append(slot)
            current += timedelta(days=1)

        results.append({
            "therapistId": tid,
            "slots": kept,
            "nextFree": next_free,
            "openCount": open_count,
        })

    return {
        "fromDate": date_from,
        "toDate": date_to,
        "therapists": results,
        "unavailable": unavailable,
    }


async def get_working_days(db: Prisma, therapist_id: str) -> list[str]:
    # Only days the therapist keeps an `open` slot count. Non-selected days are
    # stamped `off` by `generate_availability`, so without the filter every day
    # of the generated range read as a working day.
    rows = await db.availabilityslot.find_many(
        where={"therapistId": therapist_id, "status": "open"},
        distinct=["date"],
    )
    dow_names = {0: "Sun", 1: "Mon", 2: "Tue", 3: "Wed", 4: "Thu", 5: "Fri", 6: "Sat"}
    days_set: set[str] = set()
    for row in rows:
        try:
            d = date.fromisoformat(row.date)
            days_set.add(dow_names[d.isoweekday() % 7])
        except ValueError:
            continue
    return sorted(days_set, key=lambda x: list(dow_names.values()).index(x))


async def get_audit_entries(db: Prisma, therapist_id: str, limit: int = 5, offset: int = 0) -> dict:
    where = {"therapistId": therapist_id}
    total = await db.auditlogentry.count(where=where)
    rows = await db.auditlogentry.find_many(
        where=where,
        order={"createdAt": "desc"},
        take=limit,
        skip=offset,
        include={"block": True},
    )
    entries = [
        {
            "id": r.id,
            "date": r.date,
            "time": r.time,
            "reason": r.reason,
            "scope": r.scope,
            "source": r.source,
            "createdAt": r.createdAt.isoformat(),
            "dateTo": r.block.dateTo if r.block else None,
            "daysOfWeek": _parse_json_list(r.block.daysOfWeek) if r.block and r.block.daysOfWeek else [],
            "partsOfDay": _parse_json_list(r.block.partsOfDay) if r.block and r.block.partsOfDay else [],
        }
        for r in rows
    ]
    return {"entries": entries, "total": total}


async def create_audit_entry(db: Prisma, therapist_id: str, data: dict) -> dict:
    row = await db.auditlogentry.create(
        data={
            "therapistId": therapist_id,
            "date": data["date"],
            "time": data.get("time"),
            "reason": data["reason"],
            "scope": data["scope"],
            "source": data["source"],
            "blockId": data.get("blockId"),
        }
    )
    return {
        "id": row.id,
        "date": row.date,
        "time": row.time,
        "reason": row.reason,
        "scope": row.scope,
        "source": row.source,
        "createdAt": row.createdAt.isoformat(),
    }


async def delete_audit_entry(db: Prisma, therapist_id: str, entry_id: str) -> None:
    """Remove a block's audit trail — the audit log's "Undo".

    Deleting the entry of a rule-backed block also removes the block itself and
    reopens the slots it closed, because "undo this block" is the only reason
    the UI deletes an entry it just listed as a block.
    """
    row = await db.auditlogentry.find_unique(where={"id": entry_id})
    if not row or row.therapistId != therapist_id:
        return
    block_id = getattr(row, "blockId", None)
    await db.auditlogentry.delete(where={"id": entry_id})
    if not block_id:
        return

    block = await db.availabilityblock.find_first(
        where={"id": block_id, "therapistId": therapist_id}
    )
    if not block:
        return
    await db.auditlogentry.delete_many(
        where={"therapistId": therapist_id, "blockId": block_id}
    )
    await _reopen_block_slots(db, therapist_id, block)
    await db.availabilityblock.delete(where={"id": block_id})


# ─── BLOCK REQUEST SERVICE FUNCTIONS ───


async def create_block_request(db: Prisma, therapist_id: str, data: dict) -> dict:
    date_from = date.fromisoformat(data["dateFrom"])
    date_to = date.fromisoformat(data["dateTo"]) if data.get("dateTo") else date_from
    raw_dows = data.get("daysOfWeek", [])
    parts = data.get("partsOfDay", [])

    request = await db.scheduleblockrequest.create(
        data={
            "therapistId": therapist_id,
            "dateFrom": data["dateFrom"],
            "dateTo": (data.get("dateTo") or data["dateFrom"]),
            "daysOfWeek": json.dumps(raw_dows),
            "partsOfDay": json.dumps(parts),
            "reason": data.get("reason", ""),
            "notify": data.get("notify", False),
            "status": "PENDING",
        }
    )

    return {
        "id": request.id,
        "dateFrom": request.dateFrom,
        "dateTo": request.dateTo,
        "status": request.status,
        "createdAt": request.createdAt.isoformat(),
    }


async def get_pending_block_requests(db: Prisma) -> list[dict]:
    rows = await db.scheduleblockrequest.find_many(
        where={"status": "PENDING"},
        order={"createdAt": "desc"},
    )
    result = []
    for r in rows:
        therapist = await db.therapist.find_unique(where={"id": r.therapistId})
        user = await db.user.find_unique(where={"id": therapist.userId}) if therapist and hasattr(therapist, "userId") else None
        result.append({
            "id": r.id,
            "therapistId": r.therapistId,
            "therapistName": therapist.name if therapist else "",
            "therapistEmail": user.email if user else "",
            "dateFrom": r.dateFrom,
            "dateTo": r.dateTo,
            "daysOfWeek": _parse_json_list(r.daysOfWeek),
            "partsOfDay": _parse_json_list(r.partsOfDay),
            "reason": r.reason,
            "notify": r.notify,
            "status": r.status,
            "createdAt": r.createdAt.isoformat(),
        })
    return result


async def get_therapist_block_requests(db: Prisma, therapist_id: str) -> list[dict]:
    rows = await db.scheduleblockrequest.find_many(
        where={"therapistId": therapist_id},
        order={"createdAt": "desc"},
        take=20,
    )
    return [
        {
            "id": r.id,
            "dateFrom": r.dateFrom,
            "dateTo": r.dateTo,
            "daysOfWeek": _parse_json_list(r.daysOfWeek),
            "partsOfDay": _parse_json_list(r.partsOfDay),
            "reason": r.reason,
            "status": r.status,
            "adminNotes": r.adminNotes,
            "createdAt": r.createdAt.isoformat(),
        }
        for r in rows
    ]


async def approve_block_request(db: Prisma, request_id: str, admin_notes: str = "") -> dict:
    request = await db.scheduleblockrequest.find_unique(where={"id": request_id})
    if not request:
        return {"success": False, "error": "Request not found"}
    if request.status == "APPROVED":
        return {
            "success": True,
            "alreadyApproved": True,
            "therapistId": request.therapistId,
            "dateFrom": request.dateFrom,
            "dateTo": request.dateTo,
            "blocked": 0,
            "cancelledCount": 0,
            "affectedPatients": [],
        }

    await db.scheduleblockrequest.update(
        where={"id": request_id},
        data={"status": "APPROVED", "adminNotes": admin_notes},
    )

    block_data = {
        "dateFrom": request.dateFrom,
        "dateTo": request.dateTo,
        "daysOfWeek": _parse_json_list(request.daysOfWeek),
        "partsOfDay": _parse_json_list(request.partsOfDay),
        "reason": request.reason,
        "notify": request.notify,
    }
    result = await block_range(
        db, request.therapistId, block_data, cancel_booked_sessions=True
    )

    # therapistId and the span come back so the caller can tell the therapist
    # what was decided without re-reading the request.
    return {
        "success": True,
        "therapistId": request.therapistId,
        "dateFrom": request.dateFrom,
        "dateTo": request.dateTo,
        "blocked": result["blocked"],
        "cancelledCount": result["cancelledCount"],
        "affectedPatients": result["affectedPatients"],
    }


async def reject_block_request(db: Prisma, request_id: str, admin_notes: str = "") -> dict:
    request = await db.scheduleblockrequest.find_unique(where={"id": request_id})
    if not request:
        return {"success": False, "error": "Request not found"}

    await db.scheduleblockrequest.update(
        where={"id": request_id},
        data={"status": "REJECTED", "adminNotes": admin_notes},
    )

    return {
        "success": True,
        "therapistId": request.therapistId,
        "dateFrom": request.dateFrom,
        "dateTo": request.dateTo,
    }
