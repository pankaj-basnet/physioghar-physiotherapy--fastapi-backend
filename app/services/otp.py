import hashlib
import hmac
import secrets
import string
from datetime import datetime, timedelta, timezone

from jinja2 import Template
from prisma.errors import UniqueViolationError

from prisma import Prisma

from app.config import settings
from app.services.email.dispatch import dispatch_email

OTP_TEMPLATE_PATH = "app/templates/otp_email.html"

# Per email and purpose. The rate-limit middleware cannot be relied on for this:
# it keys on caller-controlled values.
MAX_CODES_PER_HOUR = 5


def generate_code() -> str:
    # secrets (not random) — an OTP is a credential and must be unpredictable.
    return "".join(secrets.choice(string.digits) for _ in range(settings.otp_length))


def new_salt() -> str:
    return secrets.token_hex(16)


def hash_code(salt: str, code: str) -> str:
    return hmac.new(
        settings.secret_key.encode(), (salt + code).encode(), hashlib.sha256
    ).hexdigest()


def claim_key(target: str, purpose: str, now: datetime) -> str:
    """Names the cooldown window `now` falls in for this target and purpose. Stored
    under a unique index, it lets exactly one of any number of concurrent
    requests create the window's code."""
    window = int(now.timestamp()) // max(1, settings.otp_resend_cooldown_seconds)
    return f"{target}:{purpose}:{window}"


def hash_matches(salt: str | None, stored_hash: str, code: str) -> bool:
    # Rows written before codes were hashed carry no salt and are never valid.
    if not salt:
        return False
    return hmac.compare_digest(stored_hash, hash_code(salt, code))


def _code_matches(record, code: str) -> bool:
    return hash_matches(record.salt, record.code, code)


def _render_otp_email(name: str, code: str, purpose: str = "signup") -> str:
    with open(OTP_TEMPLATE_PATH) as f:
        tmpl = Template(f.read(), autoescape=True)

    if purpose == "password_reset":
        return tmpl.render(
            brand_name="Sahayatri Physio",
            tagline="Your physiotherapy recovery partner",
            title="Reset your password",
            name=name.split()[0] if name else "there",
            body_line1="We received a request to reset your password. Use the code below to proceed. This code is valid for a limited time.",
            otp_label="Your password reset code",
            otp_code=code,
            body_line2="If you didn't request a password reset, you can safely ignore this email.",
            body_line3=f"This code expires in {settings.otp_expire_minutes} minutes.",
            footer_line1="Sahayatri Physio — Home-visit physiotherapy in Nepal.",
            footer_line2="This is an automated message, please do not reply.",
        )

    if purpose == "email_change":
        return tmpl.render(
            brand_name="Sahayatri Physio",
            tagline="Your physiotherapy recovery partner",
            title="Confirm your new email",
            name=name.split()[0] if name else "there",
            body_line1="We received a request to use this address as the email for your account. Use the code below to confirm it. This code is valid for a limited time.",
            otp_label="Your email change code",
            otp_code=code,
            body_line2="If you didn't request this, you can safely ignore this email. Your account email will not change.",
            body_line3=f"This code expires in {settings.otp_expire_minutes} minutes.",
            footer_line1="Sahayatri Physio — Home-visit physiotherapy in Nepal.",
            footer_line2="This is an automated message, please do not reply.",
        )

    if purpose == "login":
        return tmpl.render(
            brand_name="Sahayatri Physio",
            tagline="Your physiotherapy recovery partner",
            title="Sign in to your account",
            name=name.split()[0] if name else "there",
            body_line1="Use the code below to sign in. This code is valid for a limited time.",
            otp_label="Your sign-in code",
            otp_code=code,
            body_line2="If you didn't request to sign in, you can safely ignore this email.",
            body_line3=f"This code expires in {settings.otp_expire_minutes} minutes.",
            footer_line1="Sahayatri Physio — Home-visit physiotherapy in Nepal.",
            footer_line2="This is an automated message, please do not reply.",
        )

    return tmpl.render(
        brand_name="Sahayatri Physio",
        tagline="Your physiotherapy recovery partner",
        title="Verify your email",
        name=name.split()[0] if name else "there",
        body_line1="Use the code below to verify your email address. This code is valid for a limited time.",
        otp_label="Your verification code",
        otp_code=code,
        body_line2="If you didn't request this, you can safely ignore this email.",
        body_line3=f"This code expires in {settings.otp_expire_minutes} minutes.",
        footer_line1="Sahayatri Physio — Home-visit physiotherapy in Nepal.",
        footer_line2="This is an automated message, please do not reply.",
    )


async def send_otp_email(to: str, name: str, code: str, purpose: str = "signup") -> None:
    await dispatch_email(
        to=to,
        subject=f"Your {settings.smtp_from_name} verification code",
        html=_render_otp_email(name, code, purpose),
    )


async def create_otp(
    db: Prisma, email: str, name: str = "there", purpose: str = "signup"
) -> dict:
    now = datetime.now(timezone.utc)

    latest_unused = await db.emailverification.find_first(
        where={"email": email, "purpose": purpose, "used": False},
        order={"createdAt": "desc"},
    )

    if latest_unused:
        elapsed = (now - latest_unused.createdAt.replace(tzinfo=timezone.utc)).total_seconds()
        remaining = settings.otp_resend_cooldown_seconds - elapsed
        if remaining > 0:
            return {"created": False, "resend_after": int(remaining)}

    window = {
        "email": email,
        "purpose": purpose,
        "createdAt": {"gt": now - timedelta(hours=1)},
    }
    issued = await db.emailverification.count(where=window)
    if issued >= MAX_CODES_PER_HOUR:
        # The code whose departure from the window drops the count below the
        # cap is the (issued - cap + 1)th oldest.
        blocking = await db.emailverification.find_first(
            where=window,
            order={"createdAt": "asc"},
            skip=issued - MAX_CODES_PER_HOUR,
        )
        wait = 1
        if blocking:
            leaves = blocking.createdAt.replace(tzinfo=timezone.utc) + timedelta(hours=1)
            wait = max(1, int((leaves - now).total_seconds()))
        return {"created": False, "resend_after": wait}

    code = generate_code()
    salt = new_salt()
    # Created before the older codes are superseded: a request that loses the
    # claim must not void the winner's code.
    try:
        created = await db.emailverification.create(
            data={
                "email": email,
                "code": hash_code(salt, code),
                "salt": salt,
                "purpose": purpose,
                "expiresAt": now + timedelta(minutes=settings.otp_expire_minutes),
                "claimKey": claim_key(email, purpose, now),
            }
        )
    except UniqueViolationError:
        return {"created": False, "resend_after": settings.otp_resend_cooldown_seconds}
    await db.emailverification.update_many(
        where={"email": email, "purpose": purpose, "used": False, "id": {"not": created.id}},
        data={"used": True},
    )

    return {
        "created": True,
        "resend_after": settings.otp_resend_cooldown_seconds,
        "to": email,
        "name": name,
        "code": code,
        "purpose": purpose,
    }


async def _count_failed_attempt(db: Prisma, record, extra_guard: dict) -> None:
    await db.emailverification.update_many(
        where={
            "id": record.id,
            "attempts": {"lt": settings.otp_max_attempts},
            **extra_guard,
        },
        data={"attempts": {"increment": 1}},
    )


async def verify_otp(db: Prisma, email: str, code: str, purpose: str = "signup") -> bool:
    record = await db.emailverification.find_first(
        where={"email": email, "purpose": purpose, "used": False},
        order={"createdAt": "desc"},
    )

    now = datetime.now(timezone.utc)
    if not record or record.expiresAt < now or record.attempts >= settings.otp_max_attempts:
        return False

    # The checks live in each write's WHERE so concurrent requests cannot
    # slip past the attempt limit or both consume the same code.
    if not _code_matches(record, code):
        await _count_failed_attempt(db, record, {"used": False})
        return False

    verified = await db.emailverification.update_many(
        where={
            "id": record.id,
            "used": False,
            "attempts": {"lt": settings.otp_max_attempts},
            "expiresAt": {"gt": now},
        },
        data={"used": True, "verifiedAt": now},
    )
    return verified == 1


async def find_verified_otp(db: Prisma, email: str, purpose: str):
    """The latest code that was successfully verified and has not expired.

    ``used`` alone is not enough: a code replaced by a newer one is also marked
    used without ever having been verified.
    """
    record = await db.emailverification.find_first(
        where={"email": email, "purpose": purpose, "verifiedAt": {"not": None}},
        order={"createdAt": "desc"},
    )
    if not record or record.expiresAt < datetime.now(timezone.utc):
        return None
    return record


async def consume_verified_otp(db: Prisma, record) -> bool:
    """Spend a verified code. Only one of any number of concurrent callers wins."""
    deleted = await db.emailverification.delete_many(
        where={
            "id": record.id,
            "verifiedAt": {"not": None},
            "attempts": {"lt": settings.otp_max_attempts},
            "expiresAt": {"gt": datetime.now(timezone.utc)},
        }
    )
    return deleted == 1


async def check_verified_otp(db: Prisma, record, code: str) -> bool:
    """Check the code presented with a verified record WITHOUT spending it.

    Wrong codes count against the same attempt limit as verification. Use it
    when something else must be validated between the code check and the spend
    (the password-reuse rule); finish with ``consume_verified_otp``.
    """
    if record.attempts >= settings.otp_max_attempts:
        return False
    if not _code_matches(record, code):
        await _count_failed_attempt(db, record, {"verifiedAt": {"not": None}})
        return False
    return True


async def redeem_verified_otp(db: Prisma, record, code: str) -> bool:
    """Spend a verified code that must be presented again, as a password reset
    does. Wrong codes count against the same attempt limit as verification."""
    if not await check_verified_otp(db, record, code):
        return False
    return await consume_verified_otp(db, record)
