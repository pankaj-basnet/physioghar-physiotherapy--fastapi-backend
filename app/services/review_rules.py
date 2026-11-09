"""The rules of a review, as pure functions of a session, a review and a clock.

Nothing here touches the database, so every boundary (the exact deadline, a
visit with no end time) is unit-tested directly; the routes and the
notification producer both go through these functions and cannot disagree.
"""

from datetime import UTC, datetime, timedelta

from app.config import settings
from app.services.names import short_name

REVIEW_TAGS = (
    "ON_TIME",
    "FRIENDLY_RESPECTFUL",
    "HELPED_MY_PAIN",
    "CLEAR_EXPLANATION",
    "PROFESSIONAL",
)

VERIFIED_PATIENT = "Verified patient"


def utc_now() -> datetime:
    return datetime.now(UTC)


def _utc(moment: datetime) -> datetime:
    """A stored instant as an aware UTC one; a naive value is taken to be UTC."""
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def validate_tags(tags: list[str] | None) -> list[str]:
    """The tags as given, once every key is known and none repeats."""
    tags = list(tags or [])
    for tag in tags:
        if tag not in REVIEW_TAGS:
            raise ValueError(f"Unknown review tag: {tag}")
    if len(set(tags)) != len(tags):
        raise ValueError("Duplicate review tag")
    return tags


def visit_end(session) -> datetime:
    """When the visit ended; its date when the therapist never ended it."""
    return _utc(session.endedAt or session.date)


def rate_until(session) -> datetime:
    """The last instant a completed visit can still be rated."""
    return visit_end(session) + timedelta(days=settings.review_rating_window_days)


def editable_until(review) -> datetime:
    """The last instant a review can be edited; editing never extends it."""
    return _utc(review.createdAt) + timedelta(hours=settings.review_edit_window_hours)


def can_edit(review, now: datetime) -> bool:
    return _utc(now) <= editable_until(review)


def display_name(full_name: str | None, show_name: bool) -> str:
    """"Sita K." when the reviewer opted in, else "Verified patient"."""
    if not show_name or not (full_name or "").strip():
        return VERIFIED_PATIENT
    return short_name(full_name)


def review_state(session, review, now: datetime) -> str:
    """`NONE` | `RATABLE` | `RATED` | `CLOSED` for one session of a patient."""
    if session.status != "COMPLETED":
        return "NONE"
    if review is not None:
        return "RATED"
    return "RATABLE" if _utc(now) <= rate_until(session) else "CLOSED"
