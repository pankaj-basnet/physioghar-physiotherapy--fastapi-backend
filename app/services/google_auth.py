import logging

from google.auth import exceptions as google_exceptions
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
from prisma import Prisma
from prisma.enums import Role
from prisma.errors import UniqueViolationError
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.services.auth import generate_temp_password, hash_password
from app.services.patient import generate_referral_code

logger = logging.getLogger(__name__)

# Reused across requests so the HTTP connection to Google's cert endpoint is
# pooled instead of re-opened for every sign-in.
_transport = google_requests.Request()

# Tolerate small clock drift between this server and Google when checking
# the token's iat/exp.
_CLOCK_SKEW_SECONDS = 10


class GoogleAuthUnavailableError(RuntimeError):
    """Google Sign-In cannot be served right now (maps to HTTP 503)."""


class GoogleAuthConfigError(GoogleAuthUnavailableError):
    """GOOGLE_CLIENT_ID is not configured."""


class GoogleAccountConflictError(ValueError):
    """The email belongs to an account already linked to another Google account."""


async def verify_google_credential(credential: str) -> dict | None:
    """Verify a Google ID token (signature, issuer, audience, expiry) and return
    the identity it asserts, or None if the token is not acceptable.

    Raises GoogleAuthConfigError when no client ID is configured and
    GoogleAuthUnavailableError when Google's signing certs cannot be fetched —
    neither is the caller's fault, so they must not surface as a 401.
    """
    client_ids = settings.google_client_id_list
    if not client_ids:
        raise GoogleAuthConfigError("Google Sign-In is not configured")

    try:
        # Fetching Google's certs is blocking network I/O; keep it off the loop.
        idinfo = await run_in_threadpool(
            id_token.verify_oauth2_token,
            credential,
            _transport,
            client_ids,
            clock_skew_in_seconds=_CLOCK_SKEW_SECONDS,
        )
    except google_exceptions.TransportError as e:
        logger.warning("Google cert fetch failed: %s", e)
        raise GoogleAuthUnavailableError("Google Sign-In is temporarily unavailable") from e
    except (ValueError, google_exceptions.GoogleAuthError) as e:
        logger.info("Rejected Google ID token: %s", e)
        return None

    # Google sends a bool, but older tokens carried the string "true".
    email_verified = idinfo.get("email_verified")
    if email_verified is not True and str(email_verified).lower() != "true":
        return None
    if not idinfo.get("email") or not idinfo.get("sub"):
        return None

    return {
        "email": idinfo["email"].strip().lower(),
        "name": idinfo.get("name", ""),
        "picture": idinfo.get("picture"),
        "google_id": idinfo["sub"],
    }


async def _link_existing(db: Prisma, user, google_id: str):
    if user.googleId == google_id:
        return user
    if user.googleId:
        raise GoogleAccountConflictError(
            "This email is linked to a different Google account"
        )
    return await db.user.update(where={"id": user.id}, data={"googleId": google_id})


async def find_or_create_google_user(
    db: Prisma,
    google_user: dict,
    role: str = "PATIENT",
    referral_code: str | None = None,
):
    """Resolve the account for a verified Google identity, linking or creating
    it as needed.

    Lookup order: by Google subject id, then by email (linking the Google id on
    first sign-in). Only PATIENT accounts are created here — therapists apply
    through the application flow and admins are provisioned by admins.

    Returns a (user, created) tuple.
    """
    email = google_user.get("email")
    google_id = google_user.get("google_id")
    if not email or not google_id:
        raise ValueError("Google account has no email")

    user = await db.user.find_unique(where={"googleId": google_id})
    if user:
        return user, False

    existing = await db.user.find_unique(where={"email": email})
    if existing:
        return await _link_existing(db, existing, google_id), False

    if role == "THERAPIST":
        raise ValueError(
            "No account found for this Google email. "
            "Therapists must apply through the therapist application."
        )

    user_data = {
        "name": google_user.get("name") or email.split("@")[0],
        "email": email,
        # The account is accessed via Google/OTP; this secret is never shared.
        # hasPassword=False lets the user set a real one from their settings.
        "password": hash_password(generate_temp_password(32)),
        "hasPassword": False,
        "role": Role.PATIENT,
        "status": "APPROVED",
        "googleId": google_id,
        "referralCode": generate_referral_code(),
    }

    # Same attribution rules as /auth/signup: an existing, different patient.
    submitted_code = (referral_code or "").strip()
    if submitted_code:
        referrer = await db.user.find_first(where={"referralCode": submitted_code})
        if referrer and referrer.email != email and referrer.role == "PATIENT":
            user_data["referredByCode"] = submitted_code
            user_data["referredById"] = referrer.id

    try:
        user = await db.user.create(data=user_data)
    except UniqueViolationError:
        # A concurrent request (double-clicked button) created it first.
        existing = await db.user.find_unique(where={"email": email})
        if not existing:
            raise
        return await _link_existing(db, existing, google_id), False
    return user, True
