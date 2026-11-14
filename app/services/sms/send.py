"""Send one transactional SMS: durable, capped and idempotent.

Every attempt is an `SmsMessage` row (never the text or the code). The row is
created before the provider is called, under a unique `idempotencyKey`, so a
retry or a race for the same send reads the first row instead of sending twice.
"""

import logging
import math
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from prisma.errors import UniqueViolationError

from app.clock import nepal_midnight_utc, nepal_today
from app.config import settings
from app.services.phone import mask_phone, national_from_e164, normalize_nepal_mobile
from app.services.sms import get_provider
from app.services.sms.base import SendResult
from app.services.sms.credit_alert import schedule_low_credit_check
from prisma import Prisma

logger = logging.getLogger(__name__)

# After the provider reports it is misconfigured or out of credit, sends are
# skipped for this long instead of calling a broken provider.
HEALTH_WINDOW = timedelta(minutes=5)

_GSM7_BASIC = (
    "@\u00a3$\u00a5\u00e8\u00e9\u00f9\u00ec\u00f2\u00c7\n\u00d8\u00f8\r\u00c5\u00e5"
    "\u0394_\u03a6\u0393\u039b\u03a9\u03a0\u03a8\u03a3\u0398\u039e\u00c6\u00e6\u00df\u00c9"
    " !\"#\u00a4%&'()*+,-./0123456789:;<=>?"
    "\u00a1ABCDEFGHIJKLMNOPQRSTUVWXYZ\u00c4\u00d6\u00d1\u00dc\u00a7"
    "\u00bfabcdefghijklmnopqrstuvwxyz\u00e4\u00f6\u00f1\u00fc\u00e0"
)
# Reached through an escape septet, so each takes two.
_GSM7_EXTENDED = "^{}\\[~]|\u20ac\f"

_OTP_TEXT = "{code} is your PhysioGhar code. It expires in {minutes} min. Do not share it."

_CAP_REASONS = ("daily_cap", "monthly_cap")

# A timeout says nothing about whether the message went out, so it is counted
# against the caps like a sent one.
_TIMED_OUT = {"status": "failed", "providerCode": "network"}

Status = Literal["sent", "failed", "skipped"]

_clock = time.monotonic
_unhealthy_until: float | None = None


@dataclass(frozen=True)
class SmsOutcome:
    """`reason` is the skip reason, or the provider code of a failure; None when sent."""

    status: Status
    reason: str | None = None


@dataclass(frozen=True)
class MonthUsage:
    """`count` is messages Sparrow accepted; `spend_npr` also includes the estimated
    cost of timed-out sends, which may have been delivered and billed."""

    count: int
    spend_npr: float


@dataclass(frozen=True)
class CreditsStatus:
    provider: str
    enabled: bool
    credits_available: float | None


def render_otp_text(code: str, minutes: int) -> str:
    return _OTP_TEXT.format(code=code, minutes=minutes)


def sms_segments(text: str) -> int:
    """Segments the text costs: GSM-7 is 160 per message and 153 per part of a
    longer one; any other character makes it UCS-2, 70 and 67."""
    septets = 0
    for char in text:
        if char in _GSM7_BASIC:
            septets += 1
        elif char in _GSM7_EXTENDED:
            septets += 2
        else:
            units = len(text.encode("utf-16-le")) // 2
            return 1 if units <= 70 else math.ceil(units / 67)
    return 1 if septets <= 160 else math.ceil(septets / 153)


def reset_state() -> None:
    global _unhealthy_until
    _unhealthy_until = None


def _is_unhealthy() -> bool:
    return _unhealthy_until is not None and _clock() < _unhealthy_until


def _mark_unhealthy(result: SendResult) -> None:
    global _unhealthy_until
    if not _is_unhealthy():
        logger.error(
            "SMS provider unhealthy (response_code=%s response=%s); "
            "not sending for %d minutes",
            result.code,
            result.message,
            HEALTH_WINDOW.total_seconds() // 60,
        )
    _unhealthy_until = _clock() + HEALTH_WINDOW.total_seconds()


def _outcome(row) -> SmsOutcome:
    if row.status == "sent":
        return SmsOutcome("sent")
    if row.status == "skipped":
        return SmsOutcome("skipped", row.error)
    return SmsOutcome("failed", row.providerCode)


async def sent_today(db: Prisma) -> int:
    """Messages since Nepal midnight that went out or may have (timed out)."""
    return await db.smsmessage.count(
        where={
            "OR": [{"status": "sent"}, _TIMED_OUT],
            "createdAt": {"gte": nepal_midnight_utc(nepal_today())},
        }
    )


async def month_usage(db: Prisma) -> MonthUsage:
    """Messages sent in the current Nepal calendar month and their estimated cost,
    timed-out sends included at the estimate."""
    since = {"createdAt": {"gte": nepal_midnight_utc(nepal_today().replace(day=1))}}
    sent = {"status": "sent", **since}
    count = await db.smsmessage.count(where=sent)
    groups = await db.smsmessage.group_by(by=["status"], where=sent, sum={"costNpr": True})
    spend = float((groups[0]["_sum"]["costNpr"] if groups else 0.0) or 0.0)
    timed_out = await db.smsmessage.group_by(by=["status"], where={**_TIMED_OUT, **since}, sum={"segments": True})
    segments = (timed_out[0]["_sum"]["segments"] if timed_out else 0) or 0
    return MonthUsage(count, spend + segments * settings.sms_cost_per_sms_npr)


async def cap_reason(db: Prisma, cost: float) -> str | None:
    """Why a message costing `cost` NPR may not be sent now: `daily_cap`,
    `monthly_cap`, or None. `send_sms` and the admin status share this."""
    if await sent_today(db) >= settings.sms_daily_cap_count:
        return "daily_cap"
    if (await month_usage(db)).spend_npr + cost > settings.sms_monthly_cap_npr:
        return "monthly_cap"
    return None


def otp_cost() -> float:
    """Estimated cost of the next OTP message."""
    text = render_otp_text("0" * settings.otp_length, settings.otp_expire_minutes)
    return sms_segments(text) * settings.sms_cost_per_sms_npr


async def credits_status() -> CreditsStatus:
    """The provider and, when it is on, its live credit balance (None if unknown)."""
    provider = get_provider()
    credits = await provider.credits() if provider.enabled else None
    return CreditsStatus(provider.name, provider.enabled, credits)


async def _skip_reason(db: Prisma, provider, phone_e164: str, cost: float) -> str | None:
    if not provider.enabled:
        return "disabled"
    parsed = normalize_nepal_mobile(phone_e164)
    if parsed is None or parsed.e164 != phone_e164:
        return "non_nepal"
    if _is_unhealthy():
        return "unhealthy"
    return await cap_reason(db, cost)


async def _create(db: Prisma, data: dict):
    """The new row, or None when another call already holds the key."""
    try:
        return await db.smsmessage.create(data=data)
    except UniqueViolationError:
        return None


async def send_sms(
    db: Prisma,
    *,
    phone_e164: str,
    purpose: str,
    text: str,
    idempotency_key: str,
    user_id: str | None = None,
    ip_hash: str | None = None,
) -> SmsOutcome:
    existing = await db.smsmessage.find_unique(where={"idempotencyKey": idempotency_key})
    if existing:
        return _outcome(existing)

    provider = get_provider()
    segments = sms_segments(text)
    cost = segments * settings.sms_cost_per_sms_npr
    data = {
        "userId": user_id,
        "phoneE164": phone_e164,
        "purpose": purpose,
        "provider": provider.name,
        "segments": segments,
        "ipHash": ip_hash,
        "idempotencyKey": idempotency_key,
    }
    masked = mask_phone(phone_e164)

    reason = await _skip_reason(db, provider, phone_e164, cost)
    if reason:
        row = await _create(db, {**data, "status": "skipped", "error": reason})
        if row is None:
            return await _raced(db, idempotency_key)
        log = logger.warning if reason in _CAP_REASONS else logger.info
        log("SMS to %s skipped: %s", masked, reason)
        return SmsOutcome("skipped", reason)

    # Until the provider answers, the row says what a crash would leave behind:
    # a message that may or may not have gone out.
    row = await _create(db, {**data, "status": "failed", "providerCode": "unknown"})
    if row is None:
        return await _raced(db, idempotency_key)

    try:
        result = await provider.send(national_from_e164(phone_e164), text)
    except Exception:
        logger.exception("SMS provider raised sending to %s", masked)
        result = SendResult(ok=False, code="error", message="provider raised")

    if result.unhealthy:
        _mark_unhealthy(result)
    await db.smsmessage.update(
        where={"id": row.id},
        data={
            "status": "sent" if result.ok else "failed",
            "providerCode": result.code,
            "error": None if result.ok else (result.message or "")[:200] or None,
            "costNpr": cost if result.ok else 0,
        },
    )
    if result.ok:
        schedule_low_credit_check(provider)
        return SmsOutcome("sent")
    return SmsOutcome("failed", result.code)


async def _raced(db: Prisma, idempotency_key: str) -> SmsOutcome:
    row = await db.smsmessage.find_unique(where={"idempotencyKey": idempotency_key})
    return _outcome(row)
