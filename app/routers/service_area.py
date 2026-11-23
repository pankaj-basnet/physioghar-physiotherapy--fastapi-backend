from fastapi import APIRouter, Depends, HTTPException, Query, status
from prisma import Prisma
from prisma.enums import Role

from app import get_current_user, get_db
from app.models.base_location import (
    NOT_IN_NEPAL,
    PlaceItem,
    PlaceSearchResponse,
    TherapistServiceAreaResponse,
    TherapistServiceAreaUpdate,
)
from app.models.visit_location import in_nepal
from app.services.places import search_places
from app.services.therapist_service_area import get_service_area, save_service_area

router = APIRouter(tags=["Service area"])


def _require_therapist(user) -> None:
    if user.role != Role.THERAPIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)


@router.get("/places/search", response_model=PlaceSearchResponse)
async def search(
    q: str = Query(default="", max_length=80),
    lat: float | None = Query(default=None, ge=-90, le=90),
    lng: float | None = Query(default=None, ge=-180, le=180),
    limit: int = Query(default=8, ge=1, le=20),
    current_user=Depends(get_current_user),
):
    """Named Valley places for the base-location picker.

    Empty ``q`` lists the places nearest to ``lat``/``lng``, or a fixed set of
    well-known ones without a point.
    """
    if (lat is None) != (lng is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="lat and lng must be sent together",
        )
    if lat is not None and not in_nepal(lat, lng):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=NOT_IN_NEPAL
        )
    near = (lat, lng) if lat is not None else None
    return PlaceSearchResponse(
        items=[
            PlaceItem(
                name=p.name,
                city=p.city,
                latitude=p.latitude,
                longitude=p.longitude,
                distanceKm=round(d, 1) if d is not None else None,
            )
            for p, d in search_places(q, near, limit)
        ]
    )


@router.get("/therapists/me/service-area", response_model=TherapistServiceAreaResponse)
async def my_service_area(
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    _require_therapist(current_user)
    payload = await get_service_area(db, current_user.id)
    if payload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return payload


@router.put("/therapists/me/service-area", response_model=TherapistServiceAreaResponse)
async def save_my_service_area(
    data: TherapistServiceAreaUpdate,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    _require_therapist(current_user)
    payload = await save_service_area(db, current_user.id, data.model_dump())
    if payload is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return payload
