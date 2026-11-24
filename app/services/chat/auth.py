"""Authenticate a WebSocket by the token in its first frame.

Two kinds of token are accepted:

* **An access token**: what the mobile app already holds.
* **A chat ticket** from ``POST /chat/ws-ticket``: a 60-second token that is
  good for opening a chat socket and nothing else (its audience differs from
  access tokens, so no REST route accepts it). The web app keeps its access
  token in an httpOnly cookie; its server swaps it for a ticket, so the real
  token never reaches browser JavaScript.

Either way the same rules as ``get_current_user`` apply: the user still
exists, the token version matches (log out of all devices revokes it), and a
therapist must be APPROVED.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import jwt
from jwt import PyJWTError
from prisma import Prisma

from app.config import settings
from app.services.chat.errors import ChatError, Forbidden
from app.services.therapist_access import therapist_access_error
from app.tokens import decode_access_token

TICKET_TTL_SECONDS = 60


class Unauthorized(ChatError):
    status_code = 401
    code = "unauthorized"


def _ticket_audience() -> str:
    return f"{settings.jwt_audience}:chat-ws"


def issue_ticket(user) -> dict:
    now = datetime.now(timezone.utc)
    token = jwt.encode(
        {
            "sub": user.id,
            "ver": user.tokenVersion or 0,
            "iss": settings.jwt_issuer,
            "aud": _ticket_audience(),
            "iat": now,
            "exp": now + timedelta(seconds=TICKET_TTL_SECONDS),
        },
        settings.secret_key,
        algorithm=settings.algorithm,
    )
    return {"ticket": token, "expiresIn": TICKET_TTL_SECONDS}


def _decode(token: str) -> dict:
    try:
        return decode_access_token(token)
    except PyJWTError:
        pass
    try:
        return jwt.decode(
            token,
            settings.secret_key,
            algorithms=[settings.algorithm],
            issuer=settings.jwt_issuer,
            audience=_ticket_audience(),
            options={"verify_iat": False},
        )
    except PyJWTError:
        raise Unauthorized("Invalid or expired token") from None


async def authenticate_token(db: Prisma, token: str):
    if not token or not isinstance(token, str):
        raise Unauthorized("Missing token")
    payload = _decode(token)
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
