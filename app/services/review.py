from datetime import datetime, timedelta
from types import SimpleNamespace

from prisma import Prisma

from app.config import settings
from app.models.review import ReviewItem, ReviewResponse
from app.services.review_rules import (
    average_rating,
    can_edit,
    decode_cursor,
    display_name,
    editable_until,
    encode_cursor,
    rate_until,
    review_state,
    summarize_reviews,
    utc_now,
    visit_end,
)

# Ties in a star sort fall back to the newest review, then to the id, so a page
# boundary never lands between rows that compare equal.
REVIEW_ORDER = {
    "newest": [{"createdAt": "desc"}, {"id": "desc"}],
    "highest": [{"rating": "desc"}, {"createdAt": "desc"}, {"id": "desc"}],
    "lowest": [{"rating": "asc"}, {"createdAt": "desc"}, {"id": "desc"}],
}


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
    average = average_rating([r.rating for r in rows])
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


async def get_review_page(
    db: Prisma,
    therapist_id: str,
    *,
    sort: str,
    limit: int,
    cursor: str | None,
    skip: int = 0,
    include: dict,
):
    """One page of a therapist's reviews and the summary over all of them.

    Two queries however long the page: every review of the therapist once, for
    the summary (one `find_many`, counted in Python by `summarize_reviews`), and
    the page itself with its reviewers loaded through `include`. Prisma resumes
    after the cursor row under the same ordering, so the cursor is only a row
    id. One row more than `limit` is read to learn whether another page exists.

    Returns ``(summary, rows, next_cursor)``. `ValueError` for a cursor that is
    not a valid one for this sort; checked before the database is touched.
    """
    after = decode_cursor(cursor, sort) if cursor else None
    everything = await db.review.find_many(where={"therapistId": therapist_id})

    query: dict = {
        "where": {"therapistId": therapist_id},
        "include": include,
        "order": REVIEW_ORDER[sort],
        "take": limit + 1,
    }
    if after:
        query["cursor"] = {"id": after}
        skip += 1
    if skip:
        query["skip"] = skip
    rows = await db.review.find_many(**query)

    page = rows[:limit]
    next_cursor = encode_cursor(sort, page[-1].id) if len(rows) > limit else None
    return summarize_reviews(everything), page, next_cursor


def review_item(review) -> ReviewItem:
    patient = getattr(review, "patient", None)
    return ReviewItem(
        id=review.id,
        rating=review.rating,
        comment=review.comment,
        tags=list(review.tags or []),
        displayName=display_name(patient.name if patient else None, review.showName),
        createdAt=review.createdAt,
    )


async def get_public_reviews(
    db: Prisma, therapist_id: str, *, sort: str, limit: int, cursor: str | None
) -> dict:
    summary, rows, next_cursor = await get_review_page(
        db,
        therapist_id,
        sort=sort,
        limit=limit,
        cursor=cursor,
        include={"patient": True},
    )
    return {
        "summary": summary,
        "items": [review_item(r) for r in rows],
        "nextCursor": next_cursor,
    }


async def attach_review_state(db: Prisma, sessions: list[dict]) -> None:
    """Adds `reviewState`, `rateUntil` and `myReview` to a patient's sessions.

    The reviews of every completed session in the batch are read with one
    query. The dicts are changed in place.
    """
    completed = [s["id"] for s in sessions if s.get("status") == "COMPLETED"]
    reviews = (
        await db.review.find_many(where={"sessionId": {"in": completed}})
        if completed
        else []
    )
    by_session = {r.sessionId: r for r in reviews}
    now = utc_now()
    for s in sessions:
        visit = SimpleNamespace(
            status=s.get("status"), endedAt=s.get("endedAt"), date=s.get("date")
        )
        review = by_session.get(s["id"])
        s["reviewState"] = review_state(visit, review, now)
        if s["reviewState"] == "NONE":
            continue
        s["rateUntil"] = rate_until(visit)
        if review:
            s["myReview"] = {
                "id": review.id,
                "rating": review.rating,
                "editableUntil": editable_until(review),
                "canEdit": can_edit(review, now),
            }
