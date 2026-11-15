from prisma import Prisma


async def create_report(db: Prisma, data: dict):
    return await db.report.create(data=data)


async def get_reports_for_patient(
    db: Prisma, patient_id: str, skip=0, limit=100, *, shared_only=False
):
    """A patient's reports, newest first, with the therapist who filed each.

    ``shared_only`` is what the patient themself gets: a report the therapist
    kept private is not listed.
    """
    where: dict = {"patientId": patient_id}
    if shared_only:
        where["sharedWithPatient"] = True
    reports = await db.report.find_many(
        where=where,
        include={"therapist": True},
        skip=skip,
        take=limit,
        order={"createdAt": "desc"},
    )
    total = await db.report.count(where=where)
    return reports, total


async def get_reports_for_therapist(
    db: Prisma,
    therapist_user_id: str,
    skip=0,
    limit=6,
    *,
    patient_id: str | None = None,
    kind: str | None = None,
):
    therapist = await db.therapist.find_unique(where={"userId": therapist_user_id})
    if not therapist:
        return [], 0

    where: dict = {"therapistId": therapist.id}
    if patient_id:
        where["patientId"] = patient_id
    if kind:
        where["kind"] = kind
    reports = await db.report.find_many(
        where=where,
        include={"patient": True},
        skip=skip,
        take=limit,
        order={"createdAt": "desc"},
    )
    total = await db.report.count(where=where)
    return reports, total


async def get_report(db: Prisma, report_id: str):
    return await db.report.find_unique(where={"id": report_id})


async def update_report(db: Prisma, report_id: str, data: dict):
    return await db.report.update(where={"id": report_id}, data=data)


async def delete_report(db: Prisma, report_id: str):
    await db.report.delete(where={"id": report_id})


# -- progress cards and session notes (one of each per session) --------------

PROGRESS_CARD = "PROGRESS_CARD"
NOTE = "NOTE"
SESSION_REPORT_KINDS = [PROGRESS_CARD, NOTE]


async def get_session_reports(db: Prisma, session_id: str) -> tuple:
    """``(note, card)`` filed for a session; either may be ``None``."""
    rows = await db.report.find_many(
        where={"sessionId": session_id, "kind": {"in": SESSION_REPORT_KINDS}},
        order={"createdAt": "asc"},
    )
    note = next((r for r in rows if r.kind == NOTE), None)
    card = next((r for r in rows if r.kind == PROGRESS_CARD), None)
    return note, card


def session_report_payload(session_id: str, note, card) -> dict:
    """What ``GET``/``PUT /reports/session/{id}`` answer with."""
    rows = [r for r in (note, card) if r is not None]
    return {
        "sessionId": session_id,
        # Nothing saved yet reads as the default the edit screen starts on.
        "share": all(r.sharedWithPatient for r in rows) if rows else True,
        "notes": note.content if note is not None else "",
        "card": (
            {
                "url": card.fileUrl,
                "fileName": card.fileName,
                "fileSize": card.fileSize,
            }
            if card is not None
            else None
        ),
        "hasNotes": note is not None,
        "hasProgressCard": card is not None,
    }


async def attach_report_flags(db: Prisma, sessions: list[dict]) -> None:
    """Adds ``hasNotes`` / ``hasProgressCard`` to a page of a therapist's sessions.

    One query for the whole page. The dicts are changed in place.
    """
    ids = [s["id"] for s in sessions if s.get("id")]
    if not ids:
        return
    rows = await db.report.find_many(
        where={"sessionId": {"in": ids}, "kind": {"in": SESSION_REPORT_KINDS}}
    )
    notes = {r.sessionId for r in rows if r.kind == NOTE}
    cards = {r.sessionId for r in rows if r.kind == PROGRESS_CARD}
    for s in sessions:
        s["hasNotes"] = s.get("id") in notes
        s["hasProgressCard"] = s.get("id") in cards
