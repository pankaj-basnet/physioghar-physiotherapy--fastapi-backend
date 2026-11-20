from typing import TypedDict

from fastapi import Depends, HTTPException, Query, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWTError
from prisma import Prisma

from app import get_db
from app.services.therapist_access import therapist_access_error
from app.tokens import decode_access_token


class PaginationParams(TypedDict):
    skip: int
    limit: int


async def pagination_params(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
) -> PaginationParams:
    return {"skip": skip, "limit": limit}


async def get_or_404(db: Prisma, model: str, id: str):
    table = getattr(db, model, None)
    if table is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR)
    obj = await table.find_unique(where={"id": id})
    if obj is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return obj

security = HTTPBearer()


def _check_token_version(payload: dict, user) -> None:
    """Reject tokens issued before the latest 'log out all devices'."""
    expected = user.tokenVersion or 0
    if payload.get("ver", 0) != expected:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session revoked — please log in again",
        )


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Prisma = Depends(get_db),
):
    token = credentials.credentials
    try:
        payload = decode_access_token(token)
        user_id: str = payload.get("sub")
        if user_id is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
            )
    except PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
        )

    user = await db.user.find_unique(where={"id": user_id})
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )
    _check_token_version(payload, user)
    # A therapist who is not approved yet (or no longer) is refused with 403, not
    # 401: the session is valid, the account is just not unlocked. Routes a
    # pending therapist may use depend on get_current_user_lenient instead.
    refusal = therapist_access_error(user)
    if refusal is not None:
        raise refusal
    return user


async def get_current_user_lenient(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Prisma = Depends(get_db),
):
    """Like get_current_user but does NOT block PENDING/REJECTED therapists.

    The dependency of every route a not-yet-approved therapist may call (see
    app/services/therapist_access.py): /auth/me and the account routes, the
    profile and application routes, uploads of their own documents and photo,
    notifications and push registration, the referral summary."""
    token = credentials.credentials
    try:
        payload = decode_access_token(token)
        user_id: str = payload.get("sub")
        if user_id is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
            )
    except PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
        )

    user = await db.user.find_unique(where={"id": user_id})
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )
    _check_token_version(payload, user)
    return user


async def get_optional_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(
        HTTPBearer(auto_error=False)
    ),
    db: Prisma = Depends(get_db),
):
    """Like get_current_user but returns None instead of 401 when no/invalid
    token is provided. Used by public endpoints that customize their response
    for authenticated callers (e.g. hiding unapproved therapist profiles)."""
    if credentials is None:
        return None
    token = credentials.credentials
    try:
        payload = decode_access_token(token)
        user_id: str = payload.get("sub")
        if user_id is None:
            return None
    except PyJWTError:
        return None

    user = await db.user.find_unique(where={"id": user_id})
    if user is None:
        return None
    try:
        _check_token_version(payload, user)
    except HTTPException:
        return None
    return user


async def get_therapist_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: Prisma = Depends(get_db),
):
    """Like get_current_user but allows PENDING/INCOMPLETE therapists
    so they can complete their onboarding application."""
    token = credentials.credentials
    try:
        payload = decode_access_token(token)
        user_id: str = payload.get("sub")
        if user_id is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid token",
            )
    except PyJWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
        )

    user = await db.user.find_unique(where={"id": user_id})
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found",
        )
    _check_token_version(payload, user)
    if user.role != "THERAPIST":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Therapist access required",
        )
    return user


async def get_payout_therapist(
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """The approved therapist profile behind the caller, for earnings and payouts."""
    if current_user.role != "THERAPIST" or current_user.status != "APPROVED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an approved therapist can use payouts",
        )
    therapist = await db.therapist.find_unique(where={"userId": current_user.id})
    if therapist is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an approved therapist can use payouts",
        )
    return therapist


async def get_admin_user(
    current_user=Depends(get_current_user),
):
    if current_user.role != "ADMIN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return current_user
