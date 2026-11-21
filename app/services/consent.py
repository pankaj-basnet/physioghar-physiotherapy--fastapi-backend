"""Patient consent form.

Admin edits one draft (stored in the Setting table) and publishes it as a new,
immutable ``ConsentFormVersion``. A patient must accept the latest version, for
themselves and for each family member they book for; publishing a new version
asks everyone again. Until the first version is published nobody is asked.
"""

import json

from prisma import Prisma

from app.models.consent import (
    AdminConsentOverviewResponse,
    AdminConsentVersionSummary,
    ConsentAcceptRequest,
    ConsentContent,
    ConsentRecordDetailResponse,
    ConsentRecordResponse,
    ConsentSubjectStatus,
    ConsentVersionResponse,
    MyConsentStatusResponse,
)
from app.services.settings import get_setting, upsert_setting

DRAFT_KEY = "consent_form_draft"


class ConsentError(ValueError):
    """A request the patient or admin can fix; the message is shown as is."""


class ConsentOutdated(ConsentError):
    """The patient signed a version that is no longer the current one."""


def default_content() -> ConsentContent:
    """The starting draft before admin has written anything. Admin must review and publish it."""
    t = lambda en, ne: {"en": en, "ne": ne}  # noqa: E731
    return ConsentContent.model_validate(
        {
            "title": t("Patient consent form", "बिरामी सहमति फारम"),
            "intro": t(
                "Please read this form before your first physiotherapy visit. "
                "It explains what home physiotherapy involves and how we look after your information.",
                "पहिलो फिजियोथेरापी भेटअघि यो फारम पढ्नुहोस्। यसले घरमै हुने फिजियोथेरापी "
                "र तपाईंको जानकारी कसरी सुरक्षित राखिन्छ भन्ने बताउँछ।",
            ),
            "sections": [
                {
                    "id": "treatment",
                    "heading": t("Assessment and treatment", "जाँच र उपचार"),
                    "body": t(
                        "A licensed physiotherapist will assess your condition and may use exercise, "
                        "manual therapy, electrotherapy or other techniques. The physiotherapist will "
                        "explain each treatment, and you may ask questions or stop at any time.",
                        "इजाजतप्राप्त फिजियोथेरापिस्टले तपाईंको अवस्था जाँच गरी व्यायाम, म्यानुअल थेरापी, "
                        "इलेक्ट्रोथेरापी वा अन्य विधि प्रयोग गर्न सक्नुहुन्छ। हरेक उपचारबारे बताइनेछ, र "
                        "तपाईं जुनसुकै बेला प्रश्न सोध्न वा रोक्न सक्नुहुन्छ।",
                    ),
                },
                {
                    "id": "risks",
                    "heading": t("Risks", "जोखिम"),
                    "body": t(
                        "Physiotherapy is generally safe. Some people feel temporary soreness, tiredness "
                        "or discomfort after a session. Tell your physiotherapist about any pain, "
                        "medical condition, medication or pregnancy before treatment starts.",
                        "फिजियोथेरापी सामान्यतया सुरक्षित हुन्छ। कसैलाई सत्रपछि केही समय दुखाइ, थकान वा "
                        "असहजता हुन सक्छ। उपचार सुरु हुनुअघि कुनै दुखाइ, रोग, औषधि वा गर्भावस्थाबारे "
                        "फिजियोथेरापिस्टलाई बताउनुहोस्।",
                    ),
                },
                {
                    "id": "privacy",
                    "heading": t("Your information", "तपाईंको जानकारी"),
                    "body": t(
                        "Your health details and visit reports are shared only with the physiotherapists "
                        "treating you and the staff who arrange your care. We never sell your information.",
                        "तपाईंको स्वास्थ्य विवरण र भेट रिपोर्ट तपाईंको उपचार गर्ने फिजियोथेरापिस्ट र "
                        "सेवा मिलाउने कर्मचारीसँग मात्र साझा गरिन्छ। हामी तपाईंको जानकारी कहिल्यै बेच्दैनौं।",
                    ),
                },
            ],
            "items": [
                {
                    "id": "treatment",
                    "required": True,
                    "text": t(
                        "I agree to be assessed and treated by a PhysioGhar physiotherapist.",
                        "म PhysioGhar फिजियोथेरापिस्टबाट जाँच र उपचार गराउन सहमत छु।",
                    ),
                },
                {
                    "id": "accurate",
                    "required": True,
                    "text": t(
                        "The health information I give is true and complete to the best of my knowledge.",
                        "मैले दिएको स्वास्थ्य जानकारी मेरो जानकारीअनुसार सत्य र पूर्ण छ।",
                    ),
                },
                {
                    "id": "photos",
                    "required": False,
                    "text": t(
                        "My physiotherapist may take photos or videos of exercises to track my progress.",
                        "मेरो प्रगति हेर्न फिजियोथेरापिस्टले व्यायामको फोटो वा भिडियो लिन सक्नुहुन्छ।",
                    ),
                },
            ],
        }
    )


def _content_of(row) -> ConsentContent:
    return ConsentContent.model_validate(json.loads(row.content))


def _version_response(row) -> ConsentVersionResponse:
    return ConsentVersionResponse(
        version=row.version, content=_content_of(row), publishedAt=row.publishedAt
    )


async def latest_version(db: Prisma):
    return await db.consentformversion.find_first(order={"version": "desc"})


async def get_current(db: Prisma) -> ConsentVersionResponse | None:
    row = await latest_version(db)
    return _version_response(row) if row else None


# --- admin -------------------------------------------------------------------


async def get_draft(db: Prisma) -> ConsentContent:
    stored = await get_setting(db, DRAFT_KEY)
    if stored:
        return ConsentContent.model_validate(json.loads(stored.jsonValue))
    row = await latest_version(db)
    return _content_of(row) if row else default_content()


async def save_draft(db: Prisma, content: ConsentContent) -> ConsentContent:
    await upsert_setting(db, DRAFT_KEY, content.model_dump())
    return content


def validate_for_publish(content: ConsentContent) -> None:
    """What a form needs before patients can sign it. Nepali may be blank (English is shown)."""
    if not content.title.en.strip():
        raise ConsentError("Add a title (English) before publishing.")
    if not content.items:
        raise ConsentError("Add at least one agree item before publishing.")
    if not any(item.required for item in content.items):
        raise ConsentError("At least one agree item must be required.")
    for kind, entries in (("section", content.sections), ("item", content.items)):
        ids = [entry.id for entry in entries]
        if len(ids) != len(set(ids)):
            raise ConsentError(f"Two {kind}s share the same id.")
    for section in content.sections:
        if not section.heading.en.strip() and not section.body.en.strip():
            raise ConsentError("A section is empty. Fill it in or remove it.")
    for item in content.items:
        if not item.text.en.strip():
            raise ConsentError("Every agree item needs English text.")


async def publish(db: Prisma, admin_id: str) -> ConsentVersionResponse:
    content = await get_draft(db)
    validate_for_publish(content)
    latest = await latest_version(db)
    if latest and _content_of(latest) == content:
        raise ConsentError("Nothing has changed since the last published version.")
    row = await db.consentformversion.create(
        data={
            "version": (latest.version + 1) if latest else 1,
            "content": json.dumps(content.model_dump()),
            "publishedById": admin_id,
        }
    )
    return _version_response(row)


async def admin_overview(db: Prisma) -> AdminConsentOverviewResponse:
    draft = await get_draft(db)
    rows = await db.consentformversion.find_many(order={"version": "desc"})
    admin_ids = list({r.publishedById for r in rows if r.publishedById})
    admins = (
        {u.id: u.name for u in await db.user.find_many(where={"id": {"in": admin_ids}})}
        if admin_ids
        else {}
    )
    versions = []
    for r in rows:
        count = await db.patientconsent.count(where={"formVersionId": r.id})
        versions.append(
            AdminConsentVersionSummary(
                version=r.version,
                publishedAt=r.publishedAt,
                publishedBy=admins.get(r.publishedById),
                acceptedCount=count or 0,
            )
        )
    current = _version_response(rows[0]) if rows else None
    return AdminConsentOverviewResponse(
        draft=draft,
        draftChanged=current is None or current.content != draft,
        current=current,
        versions=versions,
    )


async def get_version(db: Prisma, version: int) -> ConsentVersionResponse | None:
    row = await db.consentformversion.find_unique(where={"version": version})
    return _version_response(row) if row else None


def _record(row, include_content: bool = False):
    user = getattr(row, "user", None)
    fields = dict(
        id=row.id,
        userId=row.userId,
        patientName=getattr(user, "name", None) or "",
        patientEmail=getattr(user, "email", None) or "",
        familyMemberId=row.familyMemberId,
        subjectName=row.subjectName,
        onBehalf=row.onBehalf,
        version=row.formVersion.version,
        signedName=row.signedName,
        acceptedItems=list(row.acceptedItems or []),
        locale=row.locale,
        createdAt=row.createdAt,
    )
    if include_content:
        return ConsentRecordDetailResponse(
            **fields,
            content=_content_of(row.formVersion),
            ipAddress=row.ipAddress,
            userAgent=row.userAgent,
        )
    return ConsentRecordResponse(**fields)


async def list_records(
    db: Prisma,
    *,
    search: str | None = None,
    version: int | None = None,
    user_id: str | None = None,
    skip: int = 0,
    limit: int = 20,
) -> tuple[list[ConsentRecordResponse], int]:
    where: dict = {}
    if version is not None:
        where["formVersion"] = {"is": {"version": version}}
    if user_id:
        where["userId"] = user_id
    if search and search.strip():
        term = search.strip()
        where["OR"] = [
            {"subjectName": {"contains": term, "mode": "insensitive"}},
            {"signedName": {"contains": term, "mode": "insensitive"}},
            {"user": {"is": {"name": {"contains": term, "mode": "insensitive"}}}},
            {"user": {"is": {"email": {"contains": term, "mode": "insensitive"}}}},
        ]
    rows = await db.patientconsent.find_many(
        where=where,
        include={"user": True, "formVersion": True},
        order={"createdAt": "desc"},
        skip=skip,
        take=limit,
    )
    total = await db.patientconsent.count(where=where)
    return [_record(r) for r in rows], total or 0


async def get_record(db: Prisma, record_id: str) -> ConsentRecordDetailResponse | None:
    row = await db.patientconsent.find_unique(
        where={"id": record_id}, include={"user": True, "formVersion": True}
    )
    return _record(row, include_content=True) if row else None


# --- patient -----------------------------------------------------------------


async def _family_members(db: Prisma, user_id: str) -> list:
    profile = await db.patientprofile.find_unique(where={"userId": user_id})
    if not profile:
        return []
    return await db.familymember.find_many(
        where={"patientId": profile.id}, order={"createdAt": "asc"}
    )


async def my_status(db: Prisma, user) -> MyConsentStatusResponse:
    current_row = await latest_version(db)
    members = await _family_members(db, user.id)
    if not current_row:
        return MyConsentStatusResponse(required=False)

    signed = await db.patientconsent.find_many(
        where={"userId": user.id, "formVersionId": current_row.id},
        order={"createdAt": "desc"},
    )
    by_subject: dict[str | None, object] = {}
    for record in signed:
        by_subject.setdefault(record.familyMemberId, record)

    def subject(member_id: str | None, name: str) -> ConsentSubjectStatus:
        record = by_subject.get(member_id)
        return ConsentSubjectStatus(
            familyMemberId=member_id,
            name=name,
            accepted=record is not None,
            acceptedVersion=current_row.version if record else None,
            acceptedAt=record.createdAt if record else None,
        )

    holder = subject(None, user.name or "")
    return MyConsentStatusResponse(
        required=not holder.accepted,
        current=_version_response(current_row),
        holder=holder,
        familyMembers=[subject(m.id, m.name) for m in members],
    )


async def accept(
    db: Prisma,
    user,
    data: ConsentAcceptRequest,
    *,
    ip_address: str | None = None,
    user_agent: str | None = None,
) -> ConsentSubjectStatus:
    current_row = await latest_version(db)
    if not current_row:
        raise ConsentError("There is no consent form to accept yet.")
    if data.version != current_row.version:
        raise ConsentOutdated(
            "The consent form was just updated. Please read the new version and sign again."
        )
    content = _content_of(current_row)
    known = {item.id for item in content.items}
    accepted = [item_id for item_id in dict.fromkeys(data.acceptedItems) if item_id in known]
    missing = [item for item in content.items if item.required and item.id not in accepted]
    if missing:
        raise ConsentError("Tick every required box to give consent.")

    subject_name = user.name or data.signedName
    if data.familyMemberId:
        members = {m.id: m for m in await _family_members(db, user.id)}
        member = members.get(data.familyMemberId)
        if not member:
            raise ConsentError("That family member isn't on your account.")
        subject_name = member.name

    record = await db.patientconsent.create(
        data={
            "user": {"connect": {"id": user.id}},
            **(
                {"familyMember": {"connect": {"id": data.familyMemberId}}}
                if data.familyMemberId
                else {}
            ),
            "subjectName": subject_name,
            "onBehalf": bool(data.familyMemberId),
            "formVersion": {"connect": {"id": current_row.id}},
            "signedName": data.signedName,
            "acceptedItems": accepted,
            "locale": data.locale if data.locale in ("en", "ne") else "en",
            "ipAddress": (ip_address or "")[:64] or None,
            "userAgent": (user_agent or "")[:300] or None,
        }
    )
    return ConsentSubjectStatus(
        familyMemberId=data.familyMemberId,
        name=subject_name,
        accepted=True,
        acceptedVersion=current_row.version,
        acceptedAt=record.createdAt,
    )


async def has_current_consent(
    db: Prisma, user_id: str, family_member_id: str | None = None
) -> bool:
    """True when nothing is published yet, or the person accepted the latest version."""
    current_row = await latest_version(db)
    if not current_row:
        return True
    found = await db.patientconsent.find_first(
        where={
            "userId": user_id,
            "formVersionId": current_row.id,
            "familyMemberId": family_member_id,
        }
    )
    return found is not None
