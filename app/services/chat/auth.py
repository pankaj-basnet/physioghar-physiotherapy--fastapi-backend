"""Authenticate a WebSocket by the token in its first frame.

The same rules as ``get_current_user``: a valid access token, a user that
still exists, the token version matching (log out of all devices revokes open
sockets on their next reconnect), and a therapist must be APPROVED.
"""

from __future__ import annotations

from jwt import PyJWTError
from prisma import Prisma

from app.services.chat.errors import ChatError, Forbidden
from app.services.therapist_access import therapist_access_error
from app.tokens import decode_access_token


class Unauthorized(ChatError):
    status_code = 401
    code = "unauthorized"


async def authenticate_token(db: Prisma, token: str):
    if not token or not isinstance(token, str):
        raise Unauthorized("Missing token")
    try:
        payload = decode_access_token(token)
    except PyJWTError:
        raise Unauthorized("Invalid or expired token") from None
    user_id = payload.get("sub")
    if not user_id:
        raise Unauthorized("Invalid token")
    user = await db.user.find_unique(where={"id": user_id})
    if user is None:
        raise Unauthorized("User not found")
    if payload.get("ver", 0) != (user.tokenVersion or 0):
        raise Unauthorized("Session revoked — please log in again")
    refusal = therapist_access_error(user)
    if refusal is not None:
        raise Forbidden(str(refusal.detail))
    return user
