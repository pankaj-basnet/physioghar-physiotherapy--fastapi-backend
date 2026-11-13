"""Referral codes, links and who may refer whom.

One place for the rules that signup, Google sign-in, the dashboards and
`/points/me/referrals` all need, so they cannot drift apart again (they used to
disagree on link format and on which roles could refer which).
"""
import logging

from prisma import Prisma

from app.config import settings

logger = logging.getLogger(__name__)

#: (referrer role, referee role) pairs that are attributed. A patient cannot
#: refer a therapist: therapist referrals pay cash, and a patient account is
#: free to create, so that pairing would be a farming vector.
ALLOWED_PAIRS = frozenset(
    {
        ("PATIENT", "PATIENT"),
        ("THERAPIST", "THERAPIST"),
        ("THERAPIST", "PATIENT"),
    }
)

_MAX_CODE_ATTEMPTS = 5


def role_name(role) -> str:
    """'PATIENT' for Role.PATIENT, 'PATIENT', or 'patient'."""
    return str(getattr(role, "value", role) or "").upper()


def can_refer(referrer_role, referee_role) -> bool:
    return (role_name(referrer_role), role_name(referee_role)) in ALLOWED_PAIRS


def referral_link(code: str) -> str:
    return "{}/r/{}".format(settings.app_public_url.rstrip("/"), code)


def _normalise_phone(phone) -> str:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    # Compare on the last 10 digits so "+977 98..." and "98..." match.
    return digits[-10:]


#: Why a code was refused, for the signup form's live check.
NOT_FOUND = "NOT_FOUND"
SELF_REFERRAL = "SELF_REFERRAL"
ROLE_NOT_ALLOWED = "ROLE_NOT_ALLOWED"
INACTIVE_REFERRER = "INACTIVE_REFERRER"


def normalise_code(code: str | None) -> str:
    return (code or "").strip().upper()


async def check_referral_code(
    db: Prisma,
    code: str | None,
    *,
    referee_role,
    referee_email: str | None = None,
    referee_phone: str | None = None,
):
    """`(referrer, None)` if this code may refer the new account, else
    `(None, reason)`. Blank code is `(None, None)`.

    Refused when the code is unknown, its owner is not an approved account
    (suspended, or a therapist still awaiting approval), it belongs to the same
    person (same email, or same phone on the last 10 digits), or the role
    pairing is not allowed.
    """
    code = normalise_code(code)
    if not code:
        return None, None
    referrer = await db.user.find_first(where={"referralCode": code})
    if referrer is None:
        return None, NOT_FOUND
    if role_name(getattr(referrer, "status", None) or "APPROVED") != "APPROVED":
        return None, INACTIVE_REFERRER
    if referee_email and (referrer.email or "").lower() == referee_email.lower():
        return None, SELF_REFERRAL
    referee_digits = _normalise_phone(referee_phone)
    if referee_digits and referee_digits == _normalise_phone(getattr(referrer, "phone", None)):
        return None, SELF_REFERRAL
    if not can_refer(referrer.role, referee_role):
        return None, ROLE_NOT_ALLOWED
    return referrer, None


async def resolve_referrer(
    db: Prisma,
    code: str | None,
    *,
    referee_role,
    referee_email: str | None,
    referee_phone: str | None = None,
):
    """The user who owns `code`, if they may refer this new account; else None."""
    referrer, _reason = await check_referral_code(
        db,
        code,
        referee_role=referee_role,
        referee_email=referee_email,
        referee_phone=referee_phone,
    )
    return referrer


class _KeepMissing(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def share_message(config: dict, role, *, code: str, link: str) -> str:
    """The ready-to-send invite text for this referrer's role, from config.

    Unknown placeholders are left as typed rather than failing, so a typo in
    the admin-edited template cannot break the referral screen.
    """
    key = (
        "referralShareMessageTherapist"
        if role_name(role) == "THERAPIST"
        else "referralShareMessagePatient"
    )
    template = str(config.get(key) or "")
    values = _KeepMissing(
        code=code,
        link=link,
        refereeDiscount=int(config.get("refereeDiscountNpr") or 0),
    )
    try:
        return template.format_map(values)
    except (ValueError, IndexError):  # a stray brace in the template
        return template


async def ensure_referral_code(db: Prisma, user) -> str:
    """The user's referral code, creating one if they have none yet."""
    if getattr(user, "referralCode", None):
        return user.referralCode

    # Looked up at call time so tests can patch the generator in one place.
    from app.services import patient as _patient

    last_error = None
    for _ in range(_MAX_CODE_ATTEMPTS):
        code = _patient.generate_referral_code()
        try:
            await db.user.update(where={"id": user.id}, data={"referralCode": code})
            return code
        except Exception as exc:  # retry only the (very rare) code collision
            if type(exc).__name__ != "UniqueViolationError":
                raise
            last_error = exc
    logger.error("Could not allocate a referral code for %s", user.id)
    raise last_error
