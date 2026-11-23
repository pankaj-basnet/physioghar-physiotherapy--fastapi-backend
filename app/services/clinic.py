from prisma import Prisma

PHOTOS = {"photos": {"order_by": {"sortOrder": "asc"}}}


async def get_clinics(
    db: Prisma,
    skip: int = 0,
    limit: int = 100,
    search: str | None = None,
    city: str | None = None,
    include_hidden: bool = False,
    review_status: str | None = None,
) -> tuple[list, int]:
    where: dict = {}
    # Clinics waiting for review, rejected or paused are for their owner and
    # admins only.
    if not include_hidden:
        where.update({"reviewStatus": "APPROVED", "isActive": True})
    elif review_status:
        where["reviewStatus"] = review_status
    if search:
        where["OR"] = [
            {"name": {"contains": search, "mode": "insensitive"}},
            {"area": {"contains": search, "mode": "insensitive"}},
            {"address": {"contains": search, "mode": "insensitive"}},
        ]
    if city:
        where["city"] = {"contains": city, "mode": "insensitive"}

    clinics = await db.clinic.find_many(
        where=where, skip=skip, take=limit, order={"createdAt": "desc"}, include=PHOTOS
    )
    total = await db.clinic.count(where=where)
    return clinics, total


async def get_clinic(db: Prisma, clinic_id: str):
    return await db.clinic.find_unique(where={"id": clinic_id}, include=PHOTOS)


async def create_clinic(
    db: Prisma,
    data: dict,
    therapist_ids: list[str] | None = None,
):
    ids = list(dict.fromkeys(therapist_ids or []))

    async with db.tx() as tx:
        if ids:
            therapists = await tx.therapist.find_many(
                where={"id": {"in": ids}}
            )
            found_ids = {therapist.id for therapist in therapists}
            missing_ids = sorted(set(ids) - found_ids)

            if missing_ids:
                raise ValueError(
                    f"Therapist IDs not found: {', '.join(missing_ids)}"
                )

        clinic = await tx.clinic.create(data=data)

        if ids:
            await tx.therapist.update_many(
                where={"id": {"in": ids}},
                data={"clinicId": clinic.id},
            )

    return clinic




async def update_clinic(
    db: Prisma,
    clinic_id: str,
    data: dict,
    therapist_ids: list[str] | None = None,
):
    ids = list(dict.fromkeys(therapist_ids or []))

    async with db.tx() as tx:
        clinic = await tx.clinic.find_unique(where={"id": clinic_id})
        if not clinic:
            return None

        if ids:
            therapists = await tx.therapist.find_many(
                where={"id": {"in": ids}}
            )
            found_ids = {therapist.id for therapist in therapists}
            missing_ids = sorted(set(ids) - found_ids)

            if missing_ids:
                raise ValueError(
                    f"Therapist IDs not found: {', '.join(missing_ids)}"
                )

        if data:
            clinic = await tx.clinic.update(
                where={"id": clinic_id},
                data=data,
            )

        if therapist_ids is not None:
            current_therapists = await tx.therapist.find_many(
                where={"clinicId": clinic_id}
            )
            ids_to_unassign = [
                therapist.id
                for therapist in current_therapists
                if therapist.id not in ids
            ]

            if ids_to_unassign:
                await tx.therapist.update_many(
                    where={"id": {"in": ids_to_unassign}},
                    data={"clinicId": None},
                )

            if ids:
                await tx.therapist.update_many(
                    where={"id": {"in": ids}},
                    data={"clinicId": clinic_id},
                )

    return clinic



async def delete_clinic(db: Prisma, clinic_id: str):
    await db.clinic.delete(where={"id": clinic_id})
