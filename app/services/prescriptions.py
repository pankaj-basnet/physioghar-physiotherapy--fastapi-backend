"""Prescriptions a patient attaches while booking a visit."""

import re

PRESCRIPTION_URL_PREFIX = "/api/v1/uploads/prescriptions"
ALLOWED_PRESCRIPTION_EXTENSIONS = {".jpg", ".jpeg", ".png", ".pdf"}
MAX_PRESCRIPTION_SIZE = 5 * 1024 * 1024


def prescription_url(owner_id: str, filename: str) -> str:
    return f"{PRESCRIPTION_URL_PREFIX}/{owner_id}/{filename}"


def is_own_prescription_url(url: str, user_id: str) -> bool:
    """Is this a link the upload route issued to this user?

    Without this a booking could point at another patient's file, and the
    therapist on that booking would then be allowed to open it.
    """
    pattern = (
        re.escape(f"{PRESCRIPTION_URL_PREFIX}/{user_id}/")
        + r"[0-9a-f]{32}\.(?:jpg|jpeg|png|pdf)"
    )
    return re.fullmatch(pattern, url) is not None
