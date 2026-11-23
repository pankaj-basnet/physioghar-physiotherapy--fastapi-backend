import unicodedata
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from prisma import Prisma
from prisma.errors import UniqueViolationError

from app.services.activity_log import log_admin_activity
from app.services.notification import log_admin_notification

MIN_RATE = 100
MAX_RATE = 100000
MAX_DETAILS = 300
MAX_LEGACY_REASON = 500
MIN_REQUIRED_TEXT = 10
# A decision stays on the therapist's request screen for this long.
DECISION_NEWS_DAYS = 14

REASON_LABELS = {
    "MORE_EXPERIENCE": "More experience",
    "NEW_CERTIFICATION": "New certification",
    "HIGH_DEMAND": "High demand",
    "OTHER": "Other",
}

_STATUS_VALUES = {"PENDING", "APPROVED", "REJECTED"}
_WITH_THERAPIST = {"therapist": {"include": {"user": True}}}


def _error(status_code: int, code: str, message: str, **extra) -> HTTPException:
    """Clients read `detail.message` for the text and `detail.code` to branch."""
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message, **extra},
    )


def _rs(amount) -> str:
    return f"Rs {float(amount):,.0f}"


def check_rate(value: float) -> float:
    """A whole-rupee rate inside the platform bounds, or a 422."""
    if not (MIN_RATE <= value <= MAX_RATE):
        raise _error(
            422,
            "RATE_OUT_OF_RANGE",
            f"The rate must be between Rs {MIN_RATE:,} and Rs {MAX_RATE:,}.",
            min=MIN_RATE,
            max=MAX_RATE,
        )
    if value != int(value):
        raise _error(
            422,
            "RATE_NOT_WHOLE",
            "The rate must be a whole number of rupees.",
        )
    return value


def _clean_text(value: str | None) -> str:
    """Trimmed, with control characters (other than line breaks) removed."""
    text = (value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        ch for ch in text if ch == "\n" or unicodedata.category(ch) != "Cc"
    )
    return text.strip()


def _reason_fields(data: dict) -> dict:
    """The reason columns of a new request, or a 422 saying what is missing."""
    code = data.get("reasonCode")
    if code is None:
        reason = _clean_text(data.get("reason"))
        if len(reason) < MIN_REQUIRED_TEXT:
            raise _error(
                422,
                "REASON_REQUIRED",
                "Choose a reason for the change.",
            )
        if len(reason) > MAX_LEGACY_REASON:
            raise _error(
                422,
                "DETAILS_TOO_LONG",
                f"Keep the reason within {MAX_LEGACY_REASON} characters.",
            )
        return {"reason": reason, "reasonCode": None, "details": None}

    details = _clean_text(data.get("details"))
    if len(details) > MAX_DETAILS:
        raise _error(
            422,
            "DETAILS_TOO_LONG",
            f"Keep the details within {MAX_DETAILS} characters.",
        )
    if code == "OTHER" and len(details) < MIN_REQUIRED_TEXT:
        raise _error(
            422,
            "DETAILS_REQUIRED",
            f"Add at least {MIN_REQUIRED_TEXT} characters of details for \"Other\".",
        )
    label = REASON_LABELS[code]
    return {
        # `reason` keeps feeding the readers that predate the reason code.
        "reason": f"{label}: {details}" if details else label,
        "reasonCode": code,
        "details": details or None,
    }


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _to_dict(r, therapist=None, user=None) -> dict:
    therapist = therapist or getattr(r, "therapist", None)
    user = user or getattr(therapist, "user", None)
    rate_from = float(r.rateFrom)
    return {
        "id": r.id,
        "therapistId": r.therapistId,
        "therapistName": therapist.name if therapist else "",
        "therapistEmail": user.email if user else "",
        "rateFrom": rate_from,
        "rateTo": float(r.rateTo),
        "reason": r.reason,
        "status": r.status,
        "adminNotes": r.adminNotes,
        "createdAt": r.createdAt.isoformat(),
        "reasonCode": getattr(r, "reasonCode", None),
        "details": getattr(r, "details", None),
        "currentRate": float(therapist.price) if therapist else None,
        "percentChange": (
            round((float(r.rateTo) - rate_from) / rate_from * 100, 1)
            if rate_from > 0
            else None
        ),
        "decidedAt": _iso(getattr(r, "decidedAt", None)),
        "decidedBy": getattr(r, "decidedBy", None),
    }


def _already_pending(request_id: str | None) -> HTTPException:
    return _error(
        status.HTTP_409_CONFLICT,
        "REQUEST_ALREADY_PENDING",
        "You already have a rate request waiting for review.",
        requestId=request_id,
    )


def _already_decided() -> HTTPException:
    return _error(
        status.HTTP_409_CONFLICT,
        "REQUEST_ALREADY_DECIDED",
        "This request was already decided.",
    )


async def create_rate_change(db: Prisma, therapist_id: str, data: dict) -> dict:
    """Create a pending session-rate change request for admin verification."""
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    if not therapist:
        raise HTTPException(status_code=404, detail="Therapist not found")

    rate_to = check_rate(float(data["rate_to"]))
    current = float(therapist.price or 0)
    if rate_to == current:
        raise _error(
            status.HTTP_400_BAD_REQUEST,
            "RATE_UNCHANGED",
            "Enter a rate different from your current one.",
        )
    reason = _reason_fields(data)

    open_request = await db.ratechangerequest.find_first(
        where={"therapistId": therapist_id, "status": "PENDING"}
    )
    if open_request:
        raise _already_pending(open_request.id)
    try:
        request = await db.ratechangerequest.create(
            data={
                "therapistId": therapist_id,
                "rateFrom": current,
                "rateTo": rate_to,
                "status": "PENDING",
                **reason,
            }
        )
    except UniqueViolationError:
        # Two taps raced past the check above; the partial unique index won.
        raise _already_pending(None)

    await log_admin_notification(
        db,
        category="rate",
        message=(
            f"Rate change request from {therapist.name}: "
            f"{_rs(current)} -> {_rs(rate_to)}"
        ),
        action_type="rate",
        action_id=request.id,
    )
    return _to_dict(request, therapist)


async def get_rate_change_current(db: Prisma, therapist) -> dict:
    """What the therapist's request screen needs in one read."""
    pending = await db.ratechangerequest.find_first(
        where={"therapistId": therapist.id, "status": "PENDING"}
    )
    decided = await db.ratechangerequest.find_first(
        where={"therapistId": therapist.id, "status": {"in": ["APPROVED", "REJECTED"]}},
        order={"updatedAt": "desc"},
    )
    if decided is not None:
        decided_at = getattr(decided, "decidedAt", None) or decided.updatedAt
        if decided_at.tzinfo is None:
            decided_at = decided_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - decided_at > timedelta(days=DECISION_NEWS_DAYS):
            decided = None
    return {
        "currentRate": float(therapist.price or 0),
        "minRate": MIN_RATE,
        "maxRate": MAX_RATE,
        "pending": _to_dict(pending, therapist) if pending else None,
        "lastDecision": _to_dict(decided, therapist) if decided else None,
    }


async def get_therapist_rate_changes(db: Prisma, therapist_id: str) -> list[dict]:
    rows = await db.ratechangerequest.find_many(
        where={"therapistId": therapist_id},
        order={"createdAt": "desc"},
        take=20,
        include=_WITH_THERAPIST,
    )
    return [_to_dict(r) for r in rows]


async def get_rate_changes_for_admin(
    db: Prisma,
    skip: int = 0,
    limit: int = 50,
    status: str | None = None,
) -> tuple[list[dict], int]:
    where: dict = {}
    if status and status.upper() in _STATUS_VALUES:
        where["status"] = status.upper()
    total = await db.ratechangerequest.count(where=where)
    rows = await db.ratechangerequest.find_many(
        where=where,
        order={"createdAt": "desc"},
        skip=skip,
        take=limit,
        include=_WITH_THERAPIST,
    )
    return [_to_dict(r) for r in rows], total


async def decide_rate_change(
    db: Prisma, admin, request_id: str, *, approve: bool, notes: str | None
) -> dict:
    """Approve or reject a pending request; exactly one decision can win.

    The status flip, the price change and the audit row commit together. Both
    writes are compare-and-set: a second approval finds no PENDING row, and a
    price that moved since the request was filed (an admin edit) fails the
    approval so the request is looked at again.
    """
    request = await db.ratechangerequest.find_unique(where={"id": request_id})
    if not request:
        raise HTTPException(status_code=404, detail="Request not found")
    if request.status != "PENDING":
        raise _already_decided()

    notes = _clean_text(notes) or None
    async with db.tx() as tx:
        changed = await tx.ratechangerequest.update_many(
            where={"id": request_id, "status": "PENDING"},
            data={
                "status": "APPROVED" if approve else "REJECTED",
                "adminNotes": notes,
                "decidedAt": datetime.now(timezone.utc),
                "decidedBy": admin.id,
            },
        )
        if not changed:
            raise _already_decided()
        if approve:
            moved = await tx.therapist.update_many(
                where={"id": request.therapistId, "price": request.rateFrom},
                data={"price": request.rateTo},
            )
            if not moved:
                raise _error(
                    status.HTTP_409_CONFLICT,
                    "RATE_STALE",
                    "The therapist's rate changed after this request was sent. "
                    "Ask them to send a new one.",
                )
        await log_admin_activity(
            tx,
            admin.id,
            "APPROVE_RATE_CHANGE" if approve else "REJECT_RATE_CHANGE",
            "RateChangeRequest",
            request_id,
            {"rateFrom": request.rateFrom, "rateTo": request.rateTo},
        )

    decided = await db.ratechangerequest.find_unique(
        where={"id": request_id}, include=_WITH_THERAPIST
    )
    return _to_dict(decided)


async def guard_direct_price_write(actor, therapist, new_price) -> None:
    """Refuse a therapist changing their own rate outside the request flow.

    An approved therapist's rate changes only through an admin-approved request,
    so a changed `price` on a profile save is a 409. The same price is accepted
    so builds that send the field on every save keep working. Anyone else may
    set a rate, inside the same bounds.
    """
    if new_price is None or therapist is None:
        return
    if float(new_price) == float(therapist.price or 0):
        return
    if actor.role == "THERAPIST" and actor.status == "APPROVED":
        raise _error(
            status.HTTP_409_CONFLICT,
            "RATE_CHANGE_REQUIRED",
            "Your session rate changes through a request to admin. "
            "Use Request a new session rate.",
        )
    check_rate(float(new_price))


def price_change_metadata(therapist, new_price) -> dict:
    """The old and new rate for an admin audit entry; empty when it is unchanged."""
    if new_price is None or float(new_price) == float(therapist.price or 0):
        return {}
    return {"priceFrom": therapist.price, "priceTo": float(new_price)}
