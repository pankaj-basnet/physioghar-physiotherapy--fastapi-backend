"""Who may start a chat with whom.

* **Patient ↔ therapist** only once they share a booking: any session between
  them that is not an unpaid hold (``PENDING_HOLD``). A cancelled or completed
  visit still counts, so follow-up questions after a visit work. Bookings for
  a family member count, because the account holder made them.
* **Admin ↔ anyone**: support.
* **Patient ↔ patient** and **therapist ↔ therapist**: never.
* **Groups** are created by admins only.

Rules apply when a conversation is *created*. An existing conversation keeps
working after, for example, the booking is cancelled, so neither side loses
the history. A therapist who is not APPROVED cannot use chat at all: the
routes depend on ``get_current_user``, which refuses them.
"""

from prisma import Prisma

from app.services.chat.errors import Forbidden, NotFound

# A hold is a slot reserved while the patient pays; it is not a booking yet.
_NOT_A_BOOKING = ["PENDING_HOLD"]


def _role(user) -> str:
    return str(getattr(user.role, "value", user.role))


async def _have_booking(db: Prisma, patient_id: str, therapist_user_id: str) -> bool:
    therapist = await db.therapist.find_unique(where={"userId": therapist_user_id})
    if therapist is None:
        return False
    count = await db.session.count(
        where={
            "patientId": patient_id,
            "therapistId": therapist.id,
            "status": {"not_in": _NOT_A_BOOKING},
        }
    )
    return count > 0


async def can_message(db: Prisma, sender, other) -> bool:
    roles = {_role(sender), _role(other)}
    if "ADMIN" in roles:
        return True
    if roles == {"PATIENT", "THERAPIST"}:
        if _role(other) == "THERAPIST" and getattr(other, "status", "APPROVED") != "APPROVED":
            return False
        patient, therapist = (sender, other) if _role(sender) == "PATIENT" else (other, sender)
        return await _have_booking(db, patient.id, therapist.id)
    return False


async def check_direct(db: Prisma, sender, other_id: str):
    """The other user, or raise. Unknown users and refusals look alike to the
    caller only in the sense that neither creates anything; the messages differ
    so the apps can explain a refusal."""
    if other_id == sender.id:
        raise Forbidden("You can't start a chat with yourself")
    other = await db.user.find_unique(where={"id": other_id})
    if other is None:
        raise NotFound("User not found")
    if not await can_message(db, sender, other):
        raise Forbidden(
            "You can chat with a therapist once you have a booking with them"
            if _role(sender) == "PATIENT"
            else "You can only chat with patients who have booked you"
            if _role(sender) == "THERAPIST"
            else "You can't message this user"
        )
    return other


def check_group_creator(creator) -> None:
    if _role(creator) != "ADMIN":
        raise Forbidden("Only the support team can create group chats")
