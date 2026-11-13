"""The refund rules an admin can change, from one place.

The claim window counts from the visit's scheduled date, because a patient
cannot judge a visit that has not happened yet. A payment with no single visit
(a package, a shop order) counts from the day it was paid.

The window closes new patient claims only. Money owed for a cancelled booking
stays owed however long ago it was paid, and a case already open carries on.
"""

import json
import logging
from datetime import date, datetime, timedelta
from decimal import Decimal

from prisma import Prisma

from app.clock import nepal_now, nepal_today, to_nepal
from app.services.settings import get_setting, upsert_setting

logger = logging.getLogger(__name__)

REFUND_POLICY_KEY = "refund-policy"

DEFAULTS = {
    "claimWindowDays": 30,
    "lateCancelHours": 24,
    "lateCancelRefundPercent": 50,
}

_LIMITS = {
    "claimWindowDays": (1, 365),
    "lateCancelHours": (1, 168),
    "lateCancelRefundPercent": (0, 100),
}


def _bounded(key: str, value) -> int:
    low, high = _LIMITS[key]
    return min(max(int(value), low), high)


async def get_refund_policy(db: Prisma) -> dict:
    """The stored policy, with the defaults for anything missing or unreadable."""
    try:
        row = await get_setting(db, REFUND_POLICY_KEY)
        stored = json.loads(row.jsonValue) if row else {}
        return {key: _bounded(key, stored.get(key, DEFAULTS[key])) for key in DEFAULTS}
    except Exception:
        logger.exception("Could not read the refund policy; using the defaults")
        return dict(DEFAULTS)


async def set_refund_policy(db: Prisma, policy: dict) -> dict:
    values = {key: _bounded(key, policy[key]) for key in DEFAULTS}
    await upsert_setting(db, REFUND_POLICY_KEY, values)
    return values


def claim_window_start(payment, session=None) -> date:
    """The day the claim window counts from."""
    scheduled = getattr(session, "date", None) if session else None
    if isinstance(scheduled, datetime):
        # Slots are stored as a bare date, so this is already the Nepal day.
        return scheduled.date()
    return to_nepal(getattr(payment, "paidAt", None) or payment.createdAt).date()


def claim_deadline(payment, session, window_days: int) -> date:
    """The last day a claim is accepted. It stays open until that day ends."""
    return claim_window_start(payment, session) + timedelta(days=window_days)


def window_is_open(deadline: date) -> bool:
    return nepal_today() <= deadline


def session_start(session) -> datetime | None:
    """A visit's scheduled start, as naive Nepal wall-clock."""
    day = getattr(session, "date", None)
    time = getattr(session, "time", None)
    if not isinstance(day, datetime) or not isinstance(time, str):
        return None
    try:
        return datetime.strptime(f"{day.date().isoformat()} {time}", "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def is_late_patient_cancellation(session, policy: dict) -> bool:
    """A patient calling a visit off inside the cutoff. Anyone else cancelling
    is never late: the patient did nothing wrong."""
    if getattr(session, "cancelledBy", None) != "PATIENT":
        return False
    start = session_start(session)
    if start is None:
        return False
    return start - nepal_now() < timedelta(hours=policy["lateCancelHours"])


def late_cancellation_amount(payment, policy: dict) -> Decimal:
    """What a late cancellation returns: the set share of the session fee. The
    platform fee is kept."""
    from app.services.payments.money import quantize, to_decimal

    fee = to_decimal(getattr(payment, "platformFee", 0) or 0)
    session_part = max(to_decimal(payment.amount) - fee, Decimal("0"))
    return quantize(session_part * Decimal(policy["lateCancelRefundPercent"]) / Decimal(100))
