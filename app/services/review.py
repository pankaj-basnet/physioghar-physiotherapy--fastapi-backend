from datetime import datetime, timedelta

from prisma import Prisma

from app.config import settings
from app.models.review import ReviewResponse
from app.services.review_rules import (
    can_edit,
    editable_until,
    review_state,
    utc_now,
    visit_end,
)


async def get_ratable_sessions(db: Prisma, patient_id: str, limit: int = 0):
    """The patient's completed, unreviewed visits whose rating window is open.

    One row per session, newest first (``limit`` 0 means no limit). The window
    is cut in the query on the visit's end (its date when it has none), so the
    database returns only candidates; the exact deadline is the rules module's.
    """
    now = utc_now()
    cutoff = now - timedelta(days=settings.review_rating_window_days)
    sessions = await db.session.find_many(
        where={
            "patientId": patient_id,
            "status": "COMPLETED",
            "review": None,
            "OR": [
                {"endedAt": {"gte": cutoff}},
                {"endedAt": None, "date": {"gte": cutoff}},
            ],
        },
        include={"therapist": True},
    )
    ratable = [s for s in sessions if review_state(s, None, now) == "RATABLE"]
    ratable.sort(key=lambda s: visit_end(s), reverse=True)
    return ratable[:limit] if limit else ratable


def review_response(review, now: datetime | None = None) -> ReviewResponse:
    """A review as the patient who wrote it sees it, with its edit deadline."""
    therapist = getattr(review, "therapist", None)
    return ReviewResponse(
        id=review.id,
        sessionId=review.sessionId,
        patientId=review.patientId,
        therapistId=review.therapistId,
        therapistName=(therapist.name if therapist else None) or "",
        rating=review.rating,
        comment=review.comment,
        tags=list(review.tags or []),
        showName=bool(review.showName),
        createdAt=review.createdAt,
        editedAt=review.editedAt,
        editableUntil=editable_until(review),
        canEdit=can_edit(review, now or utc_now()),
    )


async def create_review(db: Prisma, data: dict):
    return await db.review.create(data=data, include={"therapist": True})


async def update_review(db: Prisma, review_id: str, data: dict):
    return await db.review.update(
        where={"id": review_id}, data=data, include={"therapist": True}
    )


async def latest_ratable_session(db: Prisma, patient_id: str, therapist_id: str):
    """The patient's most recent visit with a therapist that can still be rated.

    For the request body released apps send, which names the therapist and not
    the session. ``None`` when there is none.
    """
    sessions = await db.session.find_many(
        where={
            "patientId": patient_id,
            "therapistId": therapist_id,
            "status": "COMPLETED",
            "review": None,
        },
        order={"date": "desc"},
    )
    now = utc_now()
    return next((s for s in sessions if review_state(s, None, now) == "RATABLE"), None)


async def recompute_therapist_rating(db: Prisma, therapist_id: str):
    """Sets a therapist's average rating and review count from their reviews.

    `Therapist.rating` and `.reviews` are denormalised so the list endpoints
    do not aggregate per row, which means something has to keep them true;
    nothing did, so a new review never moved the average patients see. The
    reviews themselves are the source of truth, so this recounts them rather
    than nudging the old average -- a nudge drifts the first time two reviews
    land together or a value was set by hand.
    """
    rows = await db.review.find_many(where={"therapistId": therapist_id})
    count = len(rows)
    average = round(sum(r.rating for r in rows) / count, 1) if count else 0.0
    return await db.therapist.update(
        where={"id": therapist_id},
        data={"rating": average, "reviews": count},
    )


async def get_review_by_session(db: Prisma, session_id: str):
    return await db.review.find_unique(where={"sessionId": session_id})


async def get_reviews_for_patient(db: Prisma, patient_id: str, skip=0, limit=100):
    reviews = await db.review.find_many(
        where={"patientId": patient_id},
        include={"therapist": True},
        skip=skip,
        take=limit,
        order={"createdAt": "desc"},
    )
    total = await db.review.count(where={"patientId": patient_id})
    return reviews, total
