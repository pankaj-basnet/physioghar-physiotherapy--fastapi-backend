from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from prisma import Prisma
from prisma.enums import Role

from app import (
    RateChangeListResponse,
    RateChangeRequestCreate,
    RateChangeRequestResponse,
    create_rate_change,
    get_current_user,
    get_db,
    get_rate_changes_for_admin,
    get_therapist_by_user,
    get_therapist_rate_changes,
    notify_rate_change_decided,
)
from app.deps import get_admin_user
from app.models.rate_change import RateChangeCurrentResponse, RateChangeDecision
from app.services.rate_change import decide_rate_change, get_rate_change_current

router = APIRouter(prefix="/rate-change", tags=["Rate change"])


async def _resolve_therapist(current_user, db: Prisma):
    if current_user.role != Role.THERAPIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    therapist = await get_therapist_by_user(db, current_user.id)
    if not therapist:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return therapist


@router.post(
    "",
    response_model=RateChangeRequestResponse,
    status_code=status.HTTP_201_CREATED,
)
async def request_rate_change(
    data: RateChangeRequestCreate,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    therapist = await _resolve_therapist(current_user, db)
    return await create_rate_change(db, therapist.id, data.model_dump())


@router.get("/current", response_model=RateChangeCurrentResponse)
async def current_rate_change(
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    therapist = await _resolve_therapist(current_user, db)
    return await get_rate_change_current(db, therapist)


@router.get("", response_model=RateChangeListResponse)
async def list_rate_changes(
    skip: int = 0,
    limit: int = 20,
    status: str | None = None,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role == Role.ADMIN:
        items, total = await get_rate_changes_for_admin(
            db, skip=skip, limit=limit, status=status
        )
        return RateChangeListResponse(items=items, total=total)
    therapist = await _resolve_therapist(current_user, db)
    items = await get_therapist_rate_changes(db, therapist.id)
    return RateChangeListResponse(items=items, total=len(items))


@router.put("/{request_id}/approve", response_model=RateChangeRequestResponse)
async def approve_request(
    request_id: str,
    background_tasks: BackgroundTasks,
    data: RateChangeDecision | None = None,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    notes = data.adminNotes if data else None
    result = await decide_rate_change(
        db, admin, request_id, approve=True, notes=notes
    )
    background_tasks.add_task(
        notify_rate_change_decided,
        db,
        request_id,
        therapist_id=result["therapistId"],
        approved=True,
        new_rate=result["rateTo"],
    )
    return result


@router.put("/{request_id}/reject", response_model=RateChangeRequestResponse)
async def reject_request(
    request_id: str,
    background_tasks: BackgroundTasks,
    data: RateChangeDecision | None = None,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    notes = data.adminNotes if data else None
    result = await decide_rate_change(
        db, admin, request_id, approve=False, notes=notes
    )
    background_tasks.add_task(
        notify_rate_change_decided,
        db,
        request_id,
        therapist_id=result["therapistId"],
        approved=False,
        admin_notes=result["adminNotes"],
    )
    return result
