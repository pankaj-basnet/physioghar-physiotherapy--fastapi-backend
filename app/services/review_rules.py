"""The rules of a review, as pure functions of a session, a review and a clock.

Nothing here touches the database, so every boundary (the exact deadline, a
visit with no end time) is unit-tested directly; the routes and the
notification producer both go through these functions and cannot disagree.
"""

import base64
import binascii
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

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


def average_rating(ratings: list[int]) -> float:
    """The mean to one decimal, halves rounded up (4.25 is 4.3, not 4.2)."""
    if not ratings:
        return 0.0
    mean = Decimal(sum(ratings)) / Decimal(len(ratings))
    return float(mean.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP))


def summarize_reviews(reviews) -> dict:
    """The ratings summary of a therapist: average, count, histogram, top tags.

    The distribution always has all five keys. Tags with equal counts keep the
    order of `REVIEW_TAGS`, so the same data always gives the same answer.
    """
    counts = Counter(r.rating for r in reviews)
    tags = Counter(tag for r in reviews for tag in r.tags)
    ranked = sorted(tags, key=lambda t: (-tags[t], _tag_position(t)))
    return {
        "average": average_rating([r.rating for r in reviews]),
        "count": len(reviews),
        "distribution": {str(star): counts[star] for star in (5, 4, 3, 2, 1)},
        "topTags": [{"tag": t, "count": tags[t]} for t in ranked[:4]],
    }


def _tag_position(tag: str) -> int:
    return REVIEW_TAGS.index(tag) if tag in REVIEW_TAGS else len(REVIEW_TAGS)


def encode_cursor(sort: str, review_id: str) -> str:
    """An opaque page cursor: the row to resume after, and the sort it belongs to."""
    raw = json.dumps({"sort": sort, "id": review_id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str, sort: str) -> str:
    """The row id a cursor resumes after; `ValueError` when it is not ours."""
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode()))
        row_id = data["id"]
        if data["sort"] != sort or not isinstance(row_id, str) or not row_id:
            raise ValueError
    except (ValueError, KeyError, TypeError, binascii.Error) as exc:
        raise ValueError("Invalid cursor") from exc
    return row_id
