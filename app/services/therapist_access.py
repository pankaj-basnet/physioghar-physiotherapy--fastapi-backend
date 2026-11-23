"""What a therapist who is not APPROVED may do (SCRUM-136).

A therapist signs up as PENDING and can log in straight away, but only the
application, profile, notification and account routes work until an admin
approves them. Everything else answers 403 with the message below.

403, never 401: the apps treat 401 as an expired session and sign the user out,
and a pending therapist's session is perfectly valid.

The status is read from the database on every request (``get_current_user``
loads the user row), so an approval takes effect on the very next call with no
token refresh.

Routes a pending therapist may use depend on ``get_current_user_lenient`` (or
``get_therapist_user``); every other route depends on ``get_current_user`` and is
blocked by default. A new route is therefore blocked until someone decides it
is not a working feature.
"""

from fastapi import HTTPException, status

# The one copy of each message. Clients show the text; do not reword it.
PENDING_VERIFICATION_MESSAGE = (
    "Your account is pending verification. "
    "This unlocks once an admin approves your profile."
)
NOT_APPROVED_MESSAGE = "Your application was not approved. Please contact support."


def therapist_access_error(user) -> HTTPException | None:
    """The refusal for a therapist who is not APPROVED, or None if they may pass.

    Patients and admins always pass. A PENDING therapist gets the pending
    message; REJECTED (which is also what an admin suspension stores) and any
    other status get the not-approved message.
    """
    if getattr(user, "role", None) != "THERAPIST":
        return None
    user_status = getattr(user, "status", None)
    if user_status == "APPROVED":
        return None
    detail = (
        PENDING_VERIFICATION_MESSAGE
        if user_status == "PENDING"
        else NOT_APPROVED_MESSAGE
    )
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)
