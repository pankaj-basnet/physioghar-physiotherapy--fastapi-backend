from prisma import Prisma


async def get_completed_sessions_without_review(db: Prisma, patient_id: str, limit: int = 0):
    reviewed = await db.review.find_many(
        where={"patientId": patient_id},
    )
    reviewed_ids = [r.therapistId for r in reviewed]

    where: dict = {
        "patientId": patient_id,
        "status": "COMPLETED",
        "review": None,
    }
    if reviewed_ids:
        where["therapistId"] = {"notIn": reviewed_ids}

    sessions = await db.session.find_many(
        where=where,
        include={
            "therapist": True,
        },
        order={"date": "desc"},
    )
    seen: set[str] = set()
    unique: list = []
    for s in sessions:
        if s.therapistId not in seen:
            seen.add(s.therapistId)
            unique.append(s)
            if limit and len(unique) >= limit:
                break
    return unique


async def create_review(db: Prisma, data: dict):
    return await db.review.create(data=data)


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


async def get_review_by_patient_and_therapist(db: Prisma, patient_id: str, therapist_id: str):
    return await db.review.find_first(
        where={"patientId": patient_id, "therapistId": therapist_id},
    )


async def get_reviews_for_patient(db: Prisma, patient_id: str, skip=0, limit=100):
    reviews = await db.review.find_many(
        where={"patientId": patient_id},
        skip=skip,
        take=limit,
        order={"createdAt": "desc"},
    )
    total = await db.review.count(where={"patientId": patient_id})
    return reviews, total
