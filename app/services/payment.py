from prisma import Prisma


async def create_payment(db: Prisma, data: dict):
    return await db.payment.create(data=data)


async def get_payments_for_user(db: Prisma, user_id: str, skip=0, limit=100):
    payments = await db.payment.find_many(
        where={"userId": user_id},
        skip=skip,
        take=limit,
        order={"createdAt": "desc"},
    )
    total = await db.payment.count(where={"userId": user_id})
    return payments, total


async def get_all_payments(db: Prisma, skip=0, limit=100):
    payments = await db.payment.find_many(
        skip=skip, take=limit, order={"createdAt": "desc"}
    )
    total = await db.payment.count()
    return payments, total


async def get_payment(db: Prisma, payment_id: str):
    return await db.payment.find_unique(where={"id": payment_id})


async def update_payment(db: Prisma, payment_id: str, data: dict):
    return await db.payment.update(where={"id": payment_id}, data=data)


def _therapist_fields(therapist) -> dict:
    return {
        "therapistName": getattr(therapist, "name", None),
        "therapistSpecialty": getattr(therapist, "specialty", None),
    }


async def therapy_details(db: Prisma, payments: list) -> dict[str, dict]:
    """What each payment was for, keyed by payment id: the therapist and visit,
    or the package. A payment only holds ids, so these are looked up in bulk.
    """
    session_ids = list({p.sessionId for p in payments if getattr(p, "sessionId", None)})
    package_ids = list(
        {p.packagePurchaseId for p in payments if getattr(p, "packagePurchaseId", None)}
    )
    sessions = (
        await db.session.find_many(where={"id": {"in": session_ids}}, include={"therapist": True})
        if session_ids
        else []
    )
    packages = (
        await db.packagepurchase.find_many(
            where={"id": {"in": package_ids}}, include={"therapist": True}
        )
        if package_ids
        else []
    )
    session_by_id = {s.id: s for s in sessions or []}
    package_by_id = {p.id: p for p in packages or []}

    details: dict[str, dict] = {}
    for payment in payments:
        session = session_by_id.get(getattr(payment, "sessionId", None))
        package = package_by_id.get(getattr(payment, "packagePurchaseId", None))
        if session is not None:
            kind = getattr(session, "type", None)
            details[payment.id] = {
                "therapistId": session.therapistId,
                **_therapist_fields(getattr(session, "therapist", None)),
                "sessionDate": getattr(session, "date", None),
                "sessionTime": getattr(session, "time", None),
                "sessionType": str(getattr(kind, "value", kind)) if kind else None,
            }
        elif package is not None:
            details[payment.id] = {
                "therapistId": package.therapistId,
                **_therapist_fields(getattr(package, "therapist", None)),
                "packageName": package.packageName,
                "packageStatus": package.status,
            }
    return details
