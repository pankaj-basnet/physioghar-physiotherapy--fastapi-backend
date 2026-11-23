from fastapi import APIRouter, Depends, HTTPException, status
from prisma import Prisma
from prisma.enums import Role

from app import (
    DeviceRegisterRequest,
    DeviceResponse,
    DeviceUnregisterRequest,
    NotificationCreate,
    NotificationListResponse,
    NotificationResponse,
    PaginationParams,
    PreferenceError,
    PreferenceItem,
    PreferencesResponse,
    PreferencesUpdateRequest,
    create_notification,
    get_admin_user,
    get_current_user_lenient,
    get_db,
    get_preferences,
    list_notifications,
    mark_all_read,
    mark_read,
    pagination_params,
    register_device,
    schedule_push,
    set_preferences,
    unregister_device,
)

router = APIRouter(prefix="/notifications", tags=["Notifications"])


async def get_push_recipient(current_user=Depends(get_current_user_lenient)):
    """Push goes to patients and therapists only; admins have no device."""
    if current_user.role not in (Role.PATIENT, Role.THERAPIST):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Push notifications are not available for this account",
        )
    return current_user


@router.get("", response_model=NotificationListResponse)
async def my_notifications(
    pagination: PaginationParams = Depends(pagination_params),
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    items, total, unread = await list_notifications(
        db, current_user.id, **pagination
    )
    return NotificationListResponse(
        notifications=[NotificationResponse.model_validate(n) for n in items],
        total=total,
        unread=unread,
    )


@router.post("/{notification_id}/read", response_model=NotificationResponse)
async def read_one(
    notification_id: str,
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    # Scoped by user inside the service, so a valid id belonging to someone
    # else is a 404 rather than a silent cross-account write.
    updated = await mark_read(db, current_user.id, notification_id)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return NotificationResponse.model_validate(updated)


@router.post("/read-all", status_code=status.HTTP_204_NO_CONTENT)
async def read_all(
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    await mark_all_read(db, current_user.id)


@router.post(
    "", response_model=NotificationResponse, status_code=status.HTTP_201_CREATED
)
async def create_for_user(
    data: NotificationCreate,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Admin-only. In-app events are raised by services, not over HTTP."""
    created = await create_notification(
        db,
        data.userId,
        type=data.type,
        title=data.title,
        body=data.body,
        ref_type=data.refType,
        ref_id=data.refId,
    )
    schedule_push(db, created)
    return NotificationResponse.model_validate(created)


@router.post("/devices", response_model=DeviceResponse)
async def register(
    data: DeviceRegisterRequest,
    current_user=Depends(get_push_recipient),
    db: Prisma = Depends(get_db),
):
    device = await register_device(
        db,
        current_user.id,
        token=data.token,
        platform=data.platform,
        locale=data.locale,
        app_version=data.appVersion,
    )
    return DeviceResponse.model_validate(device)


@router.post("/devices/unregister", status_code=status.HTTP_204_NO_CONTENT)
async def unregister(
    data: DeviceUnregisterRequest,
    current_user=Depends(get_push_recipient),
    db: Prisma = Depends(get_db),
):
    await unregister_device(db, current_user.id, data.token)


@router.get("/preferences", response_model=PreferencesResponse)
async def get_my_preferences(
    current_user=Depends(get_push_recipient),
    db: Prisma = Depends(get_db),
):
    return PreferencesResponse(
        preferences=[
            PreferenceItem.model_validate(p)
            for p in await get_preferences(db, current_user.id)
        ]
    )


@router.put("/preferences", response_model=PreferencesResponse)
async def update_my_preferences(
    data: PreferencesUpdateRequest,
    current_user=Depends(get_push_recipient),
    db: Prisma = Depends(get_db),
):
    try:
        preferences = await set_preferences(
            db,
            current_user.id,
            [(item.category, item.push) for item in data.preferences],
        )
    except PreferenceError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return PreferencesResponse(
        preferences=[PreferenceItem.model_validate(p) for p in preferences]
    )
