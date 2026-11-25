"""Who may chat with whom: a therapist and their own patients, nobody else.

* **Patient ↔ therapist** only when the patient has a real booking with that
  therapist: a session that is scheduled, running, completed, or waiting on a
  reschedule/decline decision. An unpaid hold (``PENDING_HOLD``) is not a
  booking yet, and a booking that was only ever cancelled does not make
  someone "their patient". Bookings for a family member count, because the
  account holder made them.
* Either side may open the conversation and both may write in it.
* **Admins, patient ↔ patient, therapist ↔ therapist, groups**: never.

Rules apply when a conversation is *created*. An existing conversation keeps
its history afterwards. A therapist who is not APPROVED cannot use chat at all:
the routes depend on ``get_current_user``, which refuses them, and they are
never offered as a contact.
"""

from prisma import Prisma

from app.services.chat.errors import Forbidden, NotFound

# Sessions that make a patient "this therapist's patient".
CARE_STATUSES = [
    "SCHEDULED",
    "IN_PROGRESS",
    "COMPLETED",
    "RESCHEDULE_REQUESTED",
    "DECLINE_REQUESTED",
]


def role_of(user) -> str:
    return str(getattr(user.role, "value", user.role))


async def have_care_relationship(db: Prisma, patient_id: str, therapist_user_id: str) -> bool:
    therapist = await db.therapist.find_unique(where={"userId": therapist_user_id})
    if therapist is None:
        return False
    count = await db.session.count(
        where={
            "patientId": patient_id,
            "therapistId": therapist.id,
            "status": {"in": CARE_STATUSES},
        }
    )
    return count > 0


async def can_message(db: Prisma, sender, other) -> bool:
    if {role_of(sender), role_of(other)} != {"PATIENT", "THERAPIST"}:
        return False
    patient, therapist = (sender, other) if role_of(sender) == "PATIENT" else (other, sender)
    if getattr(therapist, "status", "APPROVED") != "APPROVED":
        return False
    return await have_care_relationship(db, patient.id, therapist.id)


def _refusal(sender) -> str:
    role = role_of(sender)
    if role == "PATIENT":
        return "You can chat with a therapist once you have a booking with them"
    if role == "THERAPIST":
        return "You can only chat with your own patients"
    return "Chat is only between therapists and their patients"


async def check_direct(db: Prisma, sender, other_id: str):
    """The other user, or raise."""
    if role_of(sender) not in ("PATIENT", "THERAPIST"):
        raise Forbidden(_refusal(sender))
    if other_id == sender.id:
        raise Forbidden("You can't start a chat with yourself")
    other = await db.user.find_unique(where={"id": other_id})
    if other is None:
        raise NotFound("User not found")
    if not await can_message(db, sender, other):
        raise Forbidden(_refusal(sender))
    return other


def check_group_creator(creator) -> None:
    raise Forbidden("Group chats are not available")


async def contacts(db: Prisma, user) -> list[dict]:
    """The people this user may open a chat with, newest relationship first.

    A therapist sees their own patients; a patient sees the approved
    therapists they have booked. Everyone else has no contacts."""
    role = role_of(user)
    if role == "THERAPIST":
        therapist = await db.therapist.find_unique(where={"userId": user.id})
        if therapist is None:
            return []
        sessions = await db.session.find_many(
            where={"therapistId": therapist.id, "status": {"in": CARE_STATUSES}},
            order={"date": "desc"},
        )
        ids = list(dict.fromkeys(s.patientId for s in sessions))
        users = {u.id: u for u in await db.user.find_many(where={"id": {"in": ids}})} if ids else {}
        return [
            {"userId": uid, "name": users[uid].name, "role": "PATIENT", "therapistId": None}
            for uid in ids
            if uid in users
        ]
    if role == "PATIENT":
        sessions = await db.session.find_many(
            where={"patientId": user.id, "status": {"in": CARE_STATUSES}},
            order={"date": "desc"},
        )
        profile_ids = list(dict.fromkeys(s.therapistId for s in sessions))
        if not profile_ids:
            return []
        profiles = {t.id: t for t in await db.therapist.find_many(where={"id": {"in": profile_ids}})}
        user_ids = [profiles[p].userId for p in profile_ids if p in profiles]
        users = {u.id: u for u in await db.user.find_many(where={"id": {"in": user_ids}})}
        out = []
        for pid in profile_ids:
            profile = profiles.get(pid)
            account = users.get(profile.userId) if profile else None
            if account is None or getattr(account, "status", "APPROVED") != "APPROVED":
                continue
            out.append(
                {
                    "userId": account.id,
                    "name": profile.name or account.name,
                    "role": "THERAPIST",
                    "therapistId": pid,
                }
            )
        return out
    return []


async def therapist_user_id(db: Prisma, therapist_profile_id: str) -> str:
    """Resolve a Therapist profile id (what bookings carry) to its user id."""
    profile = await db.therapist.find_unique(where={"id": therapist_profile_id})
    if profile is None:
        raise NotFound("Therapist not found")
    return profile.userId
