"""Who may be shown a patient's photo, in one place.

A patient's face next to the fact that they book a physiotherapist says
something about their health, so it is shown only to the therapist they have
actually booked -- never to other patients, and not on the strength of a booking
that was cancelled or never paid for. Every response that carries a patient's
photo goes through here, and so does the endpoint that serves the file, so the
rule cannot drift between them.

The rule is about the *session*, not the person: a row is a session (or is
derived from one), and the photo rides along only if that session is a real
booking. A therapist's patients list, which is one row per patient, shows the
photo if any of that patient's sessions with them is.
"""

from app.media import thumb_url

# A held-but-unpaid session is not a booking, and a cancelled one is not a
# booking any more.
HIDDEN_STATUSES = ("CANCELLED", "PENDING_HOLD")


def _status_text(status) -> str:
    # Prisma enums are str subclasses; a mock or a dict may hand a plain string.
    return str(getattr(status, "value", status))


def is_real_booking(status) -> bool:
    return _status_text(status) not in HIDDEN_STATUSES


def patient_photo_links(photo: str | None, status=None) -> tuple[str | None, str | None]:
    """``(photo, thumb)`` for a patient on a row with this session ``status``.

    ``(None, None)`` when there is no photo or the session is not a booking.
    Pass no status for a row that is not tied to one session.
    """
    if not isinstance(photo, str) or not photo:
        return None, None
    if status is not None and not is_real_booking(status):
        return None, None
    return photo, thumb_url(photo)


async def profile_photos(db, user_ids) -> dict[str, str]:
    """``{userId: photo}`` for the patients among ``user_ids`` who have one.

    One query for the lot, so a list of fifty rows is a single lookup rather
    than fifty.
    """
    ids = sorted({u for u in user_ids if u})
    if not ids:
        return {}
    profiles = await db.patientprofile.find_many(where={"userId": {"in": ids}})
    return {
        p.userId: p.photo
        for p in profiles
        if isinstance(getattr(p, "photo", None), str) and p.photo
    }
