from fastapi import APIRouter, Depends, HTTPException, Query, status
from prisma import Prisma
from prisma.enums import Role

from app import (
    PaginationParams,
    ReviewPage,
    SlotRangeResponse,
    TherapistCreate,
    TherapistDashboardResponse,
    TherapistListResponse,
    TherapistProfileResponse,
    TherapistProfileUpdate,
    TherapistResponse,
    TherapistReviewsResponse,
    TherapistUpdate,
    create_therapist,
    delete_therapist,
    get_current_user,
    get_current_user_lenient,
    get_db,
    get_or_404,
    get_public_reviews,
    get_therapist,
    get_therapist_by_user,
    get_therapist_dashboard,
    get_therapist_profile,
    get_therapist_reviews,
    get_therapists,
    get_slots_for_range,
    get_optional_user,
    pagination_params,
    update_therapist,
    update_therapist_profile as update_therapist_profile_svc,
)

from app.models.therapist import TherapistSelfResponse
from app.models.visit_location import in_nepal
from app.services.coverage import round_public_km
from app.services.platform_fee import add_patient_prices
from app.services.rate_change import guard_direct_price_write, price_change_metadata
from app.services.activity_log import log_admin_activity
from app.services.therapist_service_area import moves_base_point
from app.services.service_area_check import coverage_decision, linked_area_names

router = APIRouter(prefix="/therapists", tags=["Therapists"])


@router.get("/me/dashboard", response_model=TherapistDashboardResponse)
async def dashboard(
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role != Role.THERAPIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    data = await get_therapist_dashboard(db, current_user.id)
    if not data:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return TherapistDashboardResponse(**data)


ReviewSort = Query(default="newest", pattern="^(newest|highest|lowest)$")


@router.get("/me/reviews", response_model=TherapistReviewsResponse)
async def my_reviews(
    sort: str = ReviewSort,
    # The cap and default are the ones released apps were written against; they
    # read `reviews` with `skip` and `limit`, which still work.
    limit: int = Query(default=20, ge=1, le=100),
    cursor: str | None = None,
    skip: int = Query(default=0, ge=0),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """The reviews left for the signed-in therapist, with the ratings summary."""
    if current_user.role != Role.THERAPIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    try:
        data = await get_therapist_reviews(
            db, current_user.id, sort=sort, limit=limit, cursor=cursor, skip=skip
        )
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid cursor")
    if data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return TherapistReviewsResponse(**data)


@router.get("", response_model=TherapistListResponse)
async def list_therapists(
    search: str | None = None,
    city: str | None = None,
    specialty: str | None = None,
    gender: str | None = None,
    lat: float | None = Query(default=None, ge=-90, le=90),
    lng: float | None = Query(default=None, ge=-180, le=180),
    # The patient's own city or area (free text). With it, `covers` also weighs
    # the therapist's city and admin-linked service areas, as a booking does.
    patientCity: str | None = Query(default=None, max_length=200),
    pagination: PaginationParams = Depends(pagination_params),
    db: Prisma = Depends(get_db),
):
    if (lat is None) != (lng is None):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="lat and lng must be sent together",
        )
    if lat is not None and not in_nepal(lat, lng):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="The location must be in Nepal",
        )
    therapists, total = await get_therapists(
        db,
        search=search,
        city=city,
        specialty=specialty,
        gender=gender,
        **pagination,
    )
    items = [TherapistResponse.model_validate(t) for t in therapists]
    await add_patient_prices(db, items)
    patient_city = (patientCity or "").strip() or None
    if lat is not None or patient_city is not None:
        # Same decision the booking check makes (any signal covers). Nobody is
        # hidden: the client decides how to show a therapist who does not cover
        # the patient. Admin links are read in one query for the whole page.
        links = (
            await linked_area_names(db, [t.id for t in therapists])
            if patient_city
            else {}
        )
        for item, row in zip(items, therapists):
            covers, distance = coverage_decision(
                row,
                [patient_city],
                lat,
                lng,
                linked_areas=links.get(row.id, []),
            )
            item.covers = covers
            item.distanceKm = round_public_km(distance)
    return TherapistListResponse(therapists=items, total=total)


@router.get("/me", response_model=TherapistSelfResponse)
async def my_profile(
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    if current_user.role != Role.THERAPIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    therapist = await get_therapist_by_user(db, current_user.id)
    if not therapist:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    dob = getattr(current_user, "dob", None)
    return TherapistSelfResponse.model_validate(therapist).model_copy(
        update={
            "email": current_user.email,
            "dob": dob.date().isoformat() if dob else None,
        }
    )


@router.get("/me/profile", response_model=TherapistProfileResponse)
async def my_full_profile(
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    if current_user.role != Role.THERAPIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    profile = await get_therapist_profile(db, current_user.id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return TherapistProfileResponse(**profile)


@router.put("/me/profile", response_model=TherapistProfileResponse)
async def update_my_profile(
    data: TherapistProfileUpdate,
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    import logging
    logger = logging.getLogger(__name__)
    
    if current_user.role != Role.THERAPIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    
    try:
        await guard_direct_price_write(
            current_user,
            await get_therapist_by_user(db, current_user.id),
            data.price,
        )
        logger.warning(f"Updating therapist profile for user {current_user.id}, data: {data.model_dump(exclude_none=True)}")
        profile = await update_therapist_profile_svc(
            db, current_user.id, data.model_dump(exclude_none=True)
        )
        logger.warning(f"Profile after update: {profile}")
        if not profile:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        return TherapistProfileResponse(**profile)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating therapist profile for user {current_user.id}: {type(e).__name__}: {e}")
        import traceback
        logger.error(traceback.format_exc())
        raise


@router.get("/{therapist_id}/slots", response_model=SlotRangeResponse)
async def get_therapist_slots(
    therapist_id: str,
    from_date: str,
    to_date: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    therapist = await get_or_404(db, "therapist", therapist_id)
    result = await get_slots_for_range(db, therapist.id, from_date, to_date)

    # A booked slot carries the patient's name, phone, fee and session id, and
    # this endpoint admits any authenticated user -- so a patient could read
    # another patient's contact details out of any therapist's calendar. The
    # owning therapist and an admin genuinely need those fields; nobody else
    # does, and no caller outside the therapist's own calendar reads them.
    # Everyone else still sees that the slot is taken, which is all a person
    # choosing a time needs to know.
    if not await _may_see_booking_details(db, current_user, therapist.id):
        result["slots"] = [_without_patient_details(s) for s in result["slots"]]
    return result


async def _may_see_booking_details(db: Prisma, user, therapist_id: str) -> bool:
    if user.role == Role.ADMIN:
        return True
    if user.role != Role.THERAPIST:
        return False
    own = await get_therapist_by_user(db, user.id)
    return own is not None and own.id == therapist_id


def _without_patient_details(slot: dict) -> dict:
    """Keeps date, time, status and sessionType; drops everything personal."""
    return {
        **slot,
        "patientName": None,
        "patientPhone": None,
        "fee": None,
        "sessionId": None,
    }


async def _require_visible(db: Prisma, therapist, requester) -> None:
    owner = await db.user.find_unique(where={"id": therapist.userId})
    if not owner or owner.status != "APPROVED":
        # Unverified (under review / suspended / rejected) profiles are hidden
        # from the public — only the owner and admins can fetch them.
        is_owner = requester is not None and requester.id == therapist.userId
        is_admin = requester is not None and requester.role == Role.ADMIN
        if not (is_owner or is_admin):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


@router.get("/{therapist_id}", response_model=TherapistResponse)
async def get_therapist_by_id(
    therapist_id: str,
    requester=Depends(get_optional_user),
    db: Prisma = Depends(get_db),
):
    # Not get_or_404: the profile has to carry the clinic, which an
    # INFO_ONLY therapist is rendered from.
    therapist = await get_therapist(db, therapist_id)
    if not therapist:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    await _require_visible(db, therapist, requester)
    response = TherapistResponse.model_validate(therapist)
    await add_patient_prices(db, [response])
    return response


@router.get("/{therapist_id}/reviews", response_model=ReviewPage)
async def get_therapist_reviews_by_id(
    therapist_id: str,
    sort: str = ReviewSort,
    limit: int = Query(default=10, ge=1, le=50),
    cursor: str | None = None,
    requester=Depends(get_optional_user),
    db: Prisma = Depends(get_db),
):
    """Ratings summary and a page of reviews, visible as the profile is."""
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    if not therapist:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    await _require_visible(db, therapist, requester)
    try:
        return await get_public_reviews(
            db, therapist_id, sort=sort, limit=limit, cursor=cursor
        )
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid cursor")


@router.post(
    "",
    response_model=TherapistResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_therapist_profile(
    data: TherapistCreate,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role != Role.THERAPIST:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    existing = await get_therapist_by_user(db, current_user.id)
    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Therapist profile already exists",
        )
    therapist = await create_therapist(db, current_user.id, data.model_dump())
    return TherapistResponse.model_validate(therapist)


@router.put("/{therapist_id}", response_model=TherapistResponse)
async def update_therapist_profile(
    therapist_id: str,
    data: TherapistUpdate,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    therapist = await get_or_404(db, "therapist", therapist_id)
    is_admin = current_user.role == Role.ADMIN
    if therapist.userId != current_user.id and not is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    payload = data.model_dump(exclude_none=True)
    # The label names the old point; a moved point has no name until the
    # therapist saves their service area again.
    if moves_base_point(therapist, payload):
        payload["baseLocationLabel"] = None

    # Listing type and clinic decide whether someone can be booked at all, so
    # they stay with admins. A therapist setting their own would let them opt
    # out of the booking flow, or claim a workplace they are not part of.
    restricted = {"listingType", "clinicId"} & payload.keys()
    if restricted and not is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Only an admin may change: {', '.join(sorted(restricted))}",
        )
    if "listingType" in payload and payload["listingType"] not in (
        "BOOKABLE",
        "INFO_ONLY",
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="listingType must be BOOKABLE or INFO_ONLY",
        )

    await guard_direct_price_write(current_user, therapist, payload.get("price"))
    price_change = (
        price_change_metadata(therapist, payload.get("price")) if is_admin else {}
    )

    updated = await update_therapist(db, therapist_id, payload)
    if price_change:
        await log_admin_activity(
            db, current_user.id, "UPDATE_THERAPIST", "Therapist", therapist_id,
            {"name": updated.name, **price_change},
        )
    return TherapistResponse.model_validate(updated)


@router.delete("/{therapist_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_therapist_profile(
    therapist_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    therapist = await get_or_404(db, "therapist", therapist_id)
    if therapist.userId != current_user.id and current_user.role != Role.ADMIN:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    await delete_therapist(db, therapist_id)
