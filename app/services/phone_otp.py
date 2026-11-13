"""Phone OTP store: one code table for every channel.

A code is issued under limits, delivered by SMS (or the account's email when SMS
cannot be sent), and verified once. Only a salted hash is stored. Every check
that must hold under concurrency lives in the write's WHERE clause.
"""

import hashlib
import hmac
import logging
import math
from datetime import UTC, datetime, timedelta
from typing import Literal, NamedTuple

from prisma.errors import UniqueViolationError
from prisma.models import PhoneOtp

from app.config import settings
from app.services.otp import (
    claim_key,
    generate_code,
    hash_code,
    hash_matches,
    new_salt,
    send_otp_email,
)
from app.services.phone import mask_phone
from app.services.sms.send import render_otp_text, send_sms
from prisma import Prisma

logger = logging.getLogger(__name__)

PHONE_VERIFY = "phone_verify"
LOGIN = "login"
PASSWORD_RESET = "password_reset"

MAX_CODES_PER_PHONE_PER_HOUR = 5
# Generous on purpose: carrier-grade NAT puts many users behind one public
# address. The per-phone cap and the daily and monthly caps bound the cost.
MAX_SMS_PER_IP_PER_HOUR = 30
MAX_VERIFY_CODES_PER_USER_PER_HOUR = 3
RETENTION = timedelta(days=1)
_HOUR = timedelta(hours=1)


class OtpRefusedError(Exception):
    """A code was not issued. `resend_after` is how many seconds until it can be."""

    def __init__(self, resend_after: int) -> None:
        super().__init__(resend_after)
        self.resend_after = resend_after


class OtpCooldownError(OtpRefusedError):
    """A code was issued for this phone and purpose moments ago."""


class OtpLimitError(OtpRefusedError):
    """An hourly cap is reached."""


class IssuedOtp(NamedTuple):
    otp: PhoneOtp
    code: str


def hash_ip(ip: str) -> str:
    """Keyed hash of a client address: enough to count per address, useless as one."""
    return hmac.new(settings.secret_key.encode(), ip.encode(), hashlib.sha256).hexdigest()[:32]


def _aware(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


async def _hourly_wait(table, where: dict, cap: int, now: datetime) -> int:
    """Seconds until fewer than `cap` rows matching `where` fall in the last hour;
    0 when there is room."""
    window = {**where, "createdAt": {"gt": now - _HOUR}}
    issued = await table.count(where=window)
    if issued < cap:
        return 0
    # The row whose departure from the window drops the count below the cap is
    # the (issued - cap + 1)th oldest.
    blocking = await table.find_first(
        where=window, order={"createdAt": "asc"}, skip=issued - cap
    )
    if blocking is None:
        return 1
    leaves = _aware(blocking.createdAt) + _HOUR
    return max(1, math.ceil((leaves - now).total_seconds()))


async def ip_limit_wait(db: Prisma, ip_hash: str | None) -> int:
    """Seconds until this address may trigger another SMS; 0 when it may."""
    if not ip_hash:
        return 0
    where = {"ipHash": ip_hash, "status": {"not": "skipped"}}
    return await _hourly_wait(db.smsmessage, where, MAX_SMS_PER_IP_PER_HOUR, datetime.now(UTC))


async def issue(db: Prisma, phone_e164: str, purpose: str, user_id: str | None) -> IssuedOtp:
    """Create a code for `phone_e164`, superseding any unused one for the same
    purpose. Raises `OtpCooldownError` or `OtpLimitError` instead of creating one,
    and `OtpCooldownError` for all but one of several concurrent requests."""
    now = datetime.now(UTC)
    await db.phoneotp.delete_many(where={"expiresAt": {"lt": now - RETENTION}})

    current = await db.phoneotp.find_first(
        where={"phoneE164": phone_e164, "purpose": purpose, "usedAt": None},
        order={"createdAt": "desc"},
    )
    if current:
        remaining = settings.otp_resend_cooldown_seconds - (now - _aware(current.createdAt)).total_seconds()
        if remaining > 0:
            raise OtpCooldownError(math.ceil(remaining))

    waits = [
        await _hourly_wait(db.phoneotp, {"phoneE164": phone_e164}, MAX_CODES_PER_PHONE_PER_HOUR, now)
    ]
    if purpose == PHONE_VERIFY and user_id:
        where = {"userId": user_id, "purpose": PHONE_VERIFY}
        waits.append(await _hourly_wait(db.phoneotp, where, MAX_VERIFY_CODES_PER_USER_PER_HOUR, now))
    if wait := max(waits):
        raise OtpLimitError(wait)

    code = generate_code()
    salt = new_salt()
    # Created before the older codes are superseded: a request that loses the
    # claim must not void the winner's code.
    try:
        otp = await db.phoneotp.create(
            data={
                "phoneE164": phone_e164,
                "userId": user_id,
                "purpose": purpose,
                "codeHash": hash_code(salt, code),
                "salt": salt,
                "expiresAt": now + timedelta(minutes=settings.otp_expire_minutes),
                "claimKey": claim_key(phone_e164, purpose, now),
            }
        )
    except UniqueViolationError:
        raise OtpCooldownError(settings.otp_resend_cooldown_seconds) from None
    await db.phoneotp.update_many(
        where={"phoneE164": phone_e164, "purpose": purpose, "usedAt": None, "id": {"not": otp.id}},
        data={"usedAt": now},
    )
    return IssuedOtp(otp, code)


async def deliver_otp(
    db: Prisma,
    otp: PhoneOtp,
    code: str,
    *,
    allow_email_fallback: bool,
    user,
    ip_hash: str | None = None,
) -> Literal["sms", "email"] | None:
    """Send `code` by SMS; when that is not possible and `allow_email_fallback`,
    send the same code to the account's email. Returns the channel used, or None.

    An address that has used up its SMS allowance gets the email too, so one
    shared address (a proxy) cannot lock everyone behind it out of SMS flows.
    """
    sms_allowed = not (allow_email_fallback and await ip_limit_wait(db, ip_hash))
    if sms_allowed:
        outcome = await send_sms(
            db,
            phone_e164=otp.phoneE164,
            purpose=otp.purpose,
            text=render_otp_text(code, settings.otp_expire_minutes),
            idempotency_key=f"otp:{otp.id}",
            user_id=otp.userId,
            ip_hash=ip_hash,
        )
        if outcome.status == "sent":
            return "sms"
    if allow_email_fallback and user.email:
        await send_otp_email(user.email, user.name, code, otp.purpose)
        return "email"
    return None


async def find_sms_account(db: Prisma, phone_e164: str):
    """The patient who may sign in or reset a password by SMS code on this
    number: the one account with it verified, an active patient. None when the
    number is unknown or ineligible, and when more than one account has it
    verified (the unique index is missing): which of them is meant is unknowable."""
    holders = await db.user.find_many(
        where={"phoneE164": phone_e164, "phoneVerifiedAt": {"not": None}}, take=2
    )
    if len(holders) > 1:
        logger.error(
            "More than one account has %s verified; SMS sign-in and reset are refused for it",
            mask_phone(phone_e164),
        )
        return None
    user = holders[0] if holders else None
    if user and user.role == "PATIENT" and user.status != "REJECTED":
        return user
    return None


async def check(db: Prisma, phone_e164: str, purpose: str, code: str, user_id: str):
    """The latest unused code for the phone and purpose that was issued to
    `user_id`, if `code` matches it; the code is NOT spent. A code is not valid
    for whoever holds the number later. A wrong guess counts against the attempt
    limit. Pass the result to `spend`; `verify` does both."""
    record = await db.phoneotp.find_first(
        where={"phoneE164": phone_e164, "purpose": purpose, "userId": user_id, "usedAt": None},
        order={"createdAt": "desc"},
    )
    now = datetime.now(UTC)
    if not record or _aware(record.expiresAt) < now or record.attempts >= settings.otp_max_attempts:
        return None

    if not hash_matches(record.salt, record.codeHash, code):
        await db.phoneotp.update_many(
            where={"id": record.id, "usedAt": None, "attempts": {"lt": settings.otp_max_attempts}},
            data={"attempts": {"increment": 1}},
        )
        return None
    return record


async def spend(db: Prisma, record) -> bool:
    """Spend a code returned by `check`. Only one of any concurrent callers wins."""
    now = datetime.now(UTC)
    spent = await db.phoneotp.update_many(
        where={
            "id": record.id,
            "usedAt": None,
            "attempts": {"lt": settings.otp_max_attempts},
            "expiresAt": {"gt": now},
        },
        data={"usedAt": now},
    )
    return spent == 1


async def verify(db: Prisma, phone_e164: str, purpose: str, code: str, user_id: str) -> bool:
    """Check and spend the latest unused code: a wrong guess counts against the
    attempt limit; a right one works once."""
    record = await check(db, phone_e164, purpose, code, user_id)
    return record is not None and await spend(db, record)
