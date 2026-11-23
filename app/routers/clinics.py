from fastapi import APIRouter, Depends, status, HTTPException
from prisma import Prisma
from prisma.enums import Role

from app import (
    ClinicCreate,
    ClinicListResponse,
    ClinicResponse,
    ClinicUpdate,
    create_clinic,
    delete_clinic,
    get_admin_user,
    get_clinic,
    get_clinics,
    get_db,
    get_optional_user,
    get_or_404,
    pagination_params,
    update_clinic,
    TherapistListResponse,
    TherapistResponse,
    get_therapists,
)
from app.models.work import ClinicReject
from app.services.clinic_owner import clinic_out, review_clinic
from app.services.platform_fee import add_patient_prices

router = APIRouter(prefix="/clinics", tags=["Clinics"])




@router.get("/{clinic_id}/therapists", response_model=TherapistListResponse)
async def list_therapists_for_clinic(
    clinic_id: str,
    pagination: dict = Depends(pagination_params),
    db: Prisma = Depends(get_db),
):
    await get_or_404(db, "clinic", clinic_id)

    therapists, total = await get_therapists(
        db,
        clinic_id=clinic_id,
        **pagination,
    )

    items = [TherapistResponse.model_validate(t) for t in therapists]
    await add_patient_prices(db, items)
    return TherapistListResponse(therapists=items, total=total)



@router.get("", response_model=ClinicListResponse)
async def list_clinics(
    search: str | None = None,
    city: str | None = None,
    reviewStatus: str | None = None,
    pagination: dict = Depends(pagination_params),
    user=Depends(get_optional_user),
    db: Prisma = Depends(get_db),
):
    # Admins also see the clinics waiting for review (`reviewStatus=PENDING`).
    is_admin = user is not None and user.role == Role.ADMIN
    clinics, total = await get_clinics(
        db,
        search=search,
        city=city,
        include_hidden=is_admin,
        review_status=reviewStatus,
        **pagination,
    )
    return ClinicListResponse(
        clinics=[ClinicResponse.model_validate(c) for c in clinics],
        total=total,
    )


@router.get("/{clinic_id}", response_model=ClinicResponse)
async def get_clinic_by_id(
    clinic_id: str,
    user=Depends(get_optional_user),
    db: Prisma = Depends(get_db),
):
    clinic = await get_clinic(db, clinic_id)
    is_admin = user is not None and user.role == Role.ADMIN
    hidden = clinic is not None and not (
        clinic.isActive and clinic.reviewStatus == "APPROVED"
    )
    if clinic is None or (hidden and not is_admin):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return ClinicResponse.model_validate(clinic)


@router.post("", response_model=ClinicResponse, status_code=status.HTTP_201_CREATED)
async def create_new_clinic(
    data: ClinicCreate,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    try:
        clinic = await create_clinic(
            db,
            data.model_dump(exclude={"therapistIds"}),
            therapist_ids=data.therapistIds,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    return ClinicResponse.model_validate(clinic)



@router.put("/{clinic_id}", response_model=ClinicResponse)
async def update_clinic_by_id(
    clinic_id: str,
    data: ClinicUpdate,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    payload = data.model_dump(exclude_unset=True, exclude_none=True)
    therapist_ids = payload.pop("therapistIds", None)

    try:
        updated = await update_clinic(
            db,
            clinic_id,
            payload,
            therapist_ids=therapist_ids,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    return ClinicResponse.model_validate(updated)

@router.delete("/{clinic_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_clinic_by_id(clinic_id: str, _=Depends(get_admin_user), db: Prisma = Depends(get_db)):
    await get_or_404(db, "clinic", clinic_id)
    await delete_clinic(db, clinic_id)


@router.post("/{clinic_id}/approve")
async def approve_clinic(
    clinic_id: str, _=Depends(get_admin_user), db: Prisma = Depends(get_db)
):
    return clinic_out(await review_clinic(db, clinic_id, "APPROVED"))


@router.post("/{clinic_id}/reject")
async def reject_clinic(
    clinic_id: str,
    data: ClinicReject,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return clinic_out(await review_clinic(db, clinic_id, "REJECTED", data.note))
