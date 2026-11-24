"""A therapist's work mode and the clinics they own (SCRUM-149).

Only an approved therapist reaches these (`get_current_user`); a pending one is
refused 403 like on every other working route.
"""

from fastapi import APIRouter, Depends, HTTPException, status
from prisma import Prisma
from prisma.enums import Role

from app import get_current_user, get_db
from app.models.work import (
    ClinicWrite,
    OwnClinicListResponse,
    OwnClinicResponse,
    WorkModeUpdate,
    WorkResponse,
)
from app.routers.clinic_uploads import remove_clinic_files
from app.services.clinic_owner import (
    clinic_out,
    create_owned,
    delete_owned,
    get_owned,
    list_owned,
    my_therapist,
    set_work_mode,
    update_owned,
    work_overview,
)

router = APIRouter(prefix="/therapists/me", tags=["Where I work"])


async def _therapist(db: Prisma, user):
    if user.role != Role.THERAPIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    return await my_therapist(db, user)


@router.get("/work", response_model=WorkResponse)
async def get_work(user=Depends(get_current_user), db: Prisma = Depends(get_db)):
    return await work_overview(db, await _therapist(db, user))


@router.put("/work-mode", response_model=WorkResponse)
async def put_work_mode(
    data: WorkModeUpdate,
    user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    return await set_work_mode(db, await _therapist(db, user), data.workMode)


@router.get("/clinics", response_model=OwnClinicListResponse)
async def list_my_clinics(user=Depends(get_current_user), db: Prisma = Depends(get_db)):
    therapist = await _therapist(db, user)
    return OwnClinicListResponse(
        clinics=[clinic_out(c) for c in await list_owned(db, therapist.id)]
    )


@router.post(
    "/clinics", response_model=OwnClinicResponse, status_code=status.HTTP_201_CREATED
)
async def create_my_clinic(
    data: ClinicWrite,
    user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    therapist = await _therapist(db, user)
    clinic = await create_owned(db, therapist, data)
    return clinic_out(clinic)


@router.get("/clinics/{clinic_id}", response_model=OwnClinicResponse)
async def get_my_clinic(
    clinic_id: str, user=Depends(get_current_user), db: Prisma = Depends(get_db)
):
    therapist = await _therapist(db, user)
    return clinic_out(await get_owned(db, therapist.id, clinic_id))


@router.put("/clinics/{clinic_id}", response_model=OwnClinicResponse)
async def update_my_clinic(
    clinic_id: str,
    data: ClinicWrite,
    user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    therapist = await _therapist(db, user)
    clinic = await get_owned(db, therapist.id, clinic_id)
    return clinic_out(await update_owned(db, therapist, clinic, data))


@router.delete("/clinics/{clinic_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_my_clinic(
    clinic_id: str, user=Depends(get_current_user), db: Prisma = Depends(get_db)
):
    therapist = await _therapist(db, user)
    clinic = await get_owned(db, therapist.id, clinic_id)
    await delete_owned(db, therapist, clinic)
    remove_clinic_files(clinic.id)
