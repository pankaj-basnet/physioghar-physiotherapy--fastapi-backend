"""Phone OTP: verify the caller's number, sign in and reset a password by SMS code.

The unauthenticated endpoints never reveal whether a phone belongs to an account,
whether it is eligible, or which channel carried the code: they validate the body
shape, answer 202, and do all the work after the response is sent.
"""

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from prisma.errors import UniqueViolationError

from app import (
    TokenResponse,
    delete_user_devices,
    get_current_user_lenient,
    get_db,
    hash_password,
    update_user,
    verify_password,
)
from app.config import settings
from app.exceptions import RateLimitedError
from app.models.phone_auth import (
    PhoneCodeRequest,
    PhoneLoginRequest,
    PhoneRequest,
    PhoneResetPasswordRequest,
)
from app.rate_limit.dependencies import get_client_ip
from app.routers.auth import password_reuse_error, token_response
from app.services.phone import normalize_nepal_mobile
from app.services.phone_otp import (
    LOGIN,
    PASSWORD_RESET,
    PHONE_VERIFY,
    OtpCooldownError,
    OtpLimitError,
    OtpRefusedError,
    check,
    deliver_otp,
    find_sms_account,
    hash_ip,
    ip_limit_wait,
    issue,
    spend,
    verify,
)
from prisma import Prisma

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth/phone", tags=["Phone OTP"])

_INVALID_CODE = "Invalid or expired verification code"
_ALREADY_VERIFIED_ELSEWHERE = "This phone number is already verified on another account"


def _invalid_code() -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_INVALID_CODE)


def _ip_hash(request: Request) -> str | None:
    """The address is whatever the rate limiter counts as the client's, so
    behind a proxy that forwards `X-Forwarded-For` the limit is per user."""
    ip = get_client_ip(request)
    return None if ip == "unknown" else hash_ip(ip)


def _rate_limited(refused: OtpRefusedError) -> RateLimitedError:
    if isinstance(refused, OtpCooldownError):
        message = f"Please wait {refused.resend_after} seconds before requesting a new code"
    else:
        message = "Too many codes requested. Try again later."
    return RateLimitedError(refused.resend_after, message)


# --- signed-in phone verification -------------------------------------------


@router.post("/send-otp", status_code=status.HTTP_202_ACCEPTED)
async def send_verification_code(
    request: Request,
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    phone = current_user.phoneE164
    if not phone:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No phone number on this account",
        )
    if current_user.phoneVerifiedAt:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Phone number is already verified",
        )
    # This account's number is unverified, so any verified holder is another account.
    if await db.user.find_first(where={"phoneE164": phone, "phoneVerifiedAt": {"not": None}}):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_ALREADY_VERIFIED_ELSEWHERE)

    ip_hash = _ip_hash(request)
    try:
        if wait := await ip_limit_wait(db, ip_hash):
            raise OtpLimitError(wait)
        issued = await issue(db, phone, PHONE_VERIFY, current_user.id)
    except OtpRefusedError as refused:
        raise _rate_limited(refused) from refused

    channel = await deliver_otp(
        db,
        issued.otp,
        issued.code,
        allow_email_fallback=False,
        user=current_user,
        ip_hash=ip_hash,
    )
    if channel is None:
        # Nothing was delivered: the code is void and must not hold the resend
        # cooldown, but the attempt still counts toward the hourly caps.
        await db.phoneotp.update(
            where={"id": issued.otp.id}, data={"usedAt": datetime.now(UTC), "claimKey": None}
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="SMS is unavailable right now. Try again later.",
        )
    # For debug
    # if settings.sms_provider == "console":
    #     logger.info("DEV phone verification code for %s: %s", phone, issued.code)

    return {
        "resendAfter": settings.otp_resend_cooldown_seconds,
        "expiresIn": settings.otp_expire_minutes * 60,
    }


@router.post("/verify-otp")
async def verify_phone(
    data: PhoneCodeRequest,
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    phone = current_user.phoneE164
    if not phone or not await verify(db, phone, PHONE_VERIFY, data.code, current_user.id):
        raise _invalid_code()
    # The unique index is the backstop; a database without it relies on this check.
    elsewhere = await db.user.find_first(
        where={"phoneE164": phone, "phoneVerifiedAt": {"not": None}, "id": {"not": current_user.id}}
    )
    if elsewhere:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_ALREADY_VERIFIED_ELSEWHERE)
    try:
        # The guard also fails when the number changed since the code was sent.
        marked = await db.user.update_many(
            where={"id": current_user.id, "phoneE164": phone, "phoneVerifiedAt": None},
            data={"phoneVerifiedAt": datetime.now(UTC)},
        )
    except UniqueViolationError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=_ALREADY_VERIFIED_ELSEWHERE
        ) from None
    if marked != 1:
        raise _invalid_code()
    return {"phoneVerified": True}


# --- sign in and password reset by phone ------------------------------------


async def _send_to_account(db: Prisma, raw_phone: str, purpose: str, ip_hash: str | None) -> None:
    """Issue and deliver a code if `raw_phone` belongs to an eligible patient.
    Runs after the response, so what it does or skips is invisible to the caller."""
    try:
        normalized = normalize_nepal_mobile(raw_phone)
        user = await find_sms_account(db, normalized.e164) if normalized else None
        if user is None:
            return
        try:
            issued = await issue(db, normalized.e164, purpose, user.id)
        except OtpRefusedError:
            return
        await deliver_otp(
            db,
            issued.otp,
            issued.code,
            allow_email_fallback=True,
            user=user,
            ip_hash=ip_hash,
        )
    except Exception:
        logger.exception("Phone OTP delivery failed (%s)", purpose)


def _accepted(
    data: PhoneRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Prisma,
    purpose: str,
) -> dict:
    background_tasks.add_task(_send_to_account, db, data.phone, purpose, _ip_hash(request))
    # A constant, so a phone on cooldown looks like any other.
    return {"resendAfter": settings.otp_resend_cooldown_seconds}


@router.post("/login/send-otp", status_code=status.HTTP_202_ACCEPTED)
async def send_login_code(
    data: PhoneRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Prisma = Depends(get_db),
):
    return _accepted(data, request, background_tasks, db, LOGIN)


@router.post("/forgot-password", status_code=status.HTTP_202_ACCEPTED)
async def send_reset_code(
    data: PhoneRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Prisma = Depends(get_db),
):
    return _accepted(data, request, background_tasks, db, PASSWORD_RESET)


@router.post("/login", response_model=TokenResponse)
async def login_with_phone(data: PhoneLoginRequest, db: Prisma = Depends(get_db)):
    normalized = normalize_nepal_mobile(data.phone)
    user = await find_sms_account(db, normalized.e164) if normalized else None
    if user is None or not await verify(db, normalized.e164, LOGIN, data.code, user.id):
        raise _invalid_code()
    return await token_response(db, user)


@router.post("/reset-password", status_code=status.HTTP_204_NO_CONTENT)
async def reset_password_with_phone(
    data: PhoneResetPasswordRequest, db: Prisma = Depends(get_db)
):
    normalized = normalize_nepal_mobile(data.phone)
    user = await find_sms_account(db, normalized.e164) if normalized else None
    record = (
        await check(db, normalized.e164, PASSWORD_RESET, data.code, user.id) if user else None
    )
    if record is None:
        raise _invalid_code()
    # Only after the code checked out (so an unauthenticated caller cannot probe
    # the current password) and before it is spent (so the user can retry with
    # another password on the same code, without another SMS).
    if verify_password(data.newPassword, user.password):
        raise password_reuse_error()
    if not await spend(db, record):
        raise _invalid_code()
    await update_user(
        db,
        user.id,
        {
            "password": hash_password(data.newPassword),
            "mustChangePassword": False,
            "hasPassword": True,
            # Every outstanding session was issued before the reset.
            "tokenVersion": {"increment": 1},
        },
    )
    await delete_user_devices(db, user.id)
