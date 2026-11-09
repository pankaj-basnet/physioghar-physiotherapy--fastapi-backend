from fastapi import APIRouter, Depends, HTTPException, Query, status
from prisma import Prisma
from prisma.enums import Role
from prisma.errors import UniqueViolationError

from app import (
    PaginationParams,
    ReviewCreate,
    ReviewListResponse,
    ReviewResponse,
    ReviewUpdate,
    TherapistToRate,
    create_review,
    get_current_user,
    get_db,
    get_ratable_sessions,
    get_review_by_session,
    get_reviews_for_patient,
    latest_ratable_session,
    pagination_params,
    recompute_therapist_rating,
    review_response,
    update_review,
)
from app.media import first_photo_url
from app.services.review_rules import can_edit, rate_until, review_state, utc_now

router = APIRouter(prefix="/reviews", tags=["Reviews"])

ALREADY_REVIEWED = "This session has already been reviewed"


def _patient_only(current_user) -> None:
    if current_user.role != Role.PATIENT:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)


@router.get("/to-rate", response_model=list[TherapistToRate])
@router.get(
    "/therapists-to-rate",
    response_model=list[TherapistToRate],
    deprecated=True,
    description="Alias of `/reviews/to-rate`, kept for released apps.",
)
async def list_sessions_to_rate(
    limit: int = Query(100, ge=0),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    _patient_only(current_user)

    sessions = await get_ratable_sessions(db, current_user.id, limit=limit)
    return [
        TherapistToRate(
            sessionId=s.id,
            therapistId=s.therapist.id,
            therapistName=s.therapist.name,
            therapistPhoto=first_photo_url(getattr(s.therapist, "mediaUrls", None)),
            sessionDate=s.date,
            sessionType=s.type,
            rateUntil=rate_until(s),
        )
        for s in sessions
    ]


@router.post("", response_model=ReviewResponse, status_code=status.HTTP_201_CREATED)
async def submit_review(
    data: ReviewCreate,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    _patient_only(current_user)

    if data.sessionId:
        session = await db.session.find_unique(where={"id": data.sessionId})
    else:
        session = await latest_ratable_session(db, current_user.id, data.therapistId)
        if not session:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="You have no completed session with this therapist that can still be rated",
            )
    if not session or session.patientId != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    existing = await get_review_by_session(db, session.id)
    state = review_state(session, existing, utc_now())
    if state == "NONE":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only a completed session can be reviewed",
        )
    if state == "RATED":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=ALREADY_REVIEWED)
    if state == "CLOSED":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The rating window for this session has closed",
        )

    try:
        review = await create_review(
            db,
            {
                "sessionId": session.id,
                "patientId": current_user.id,
                "therapistId": session.therapistId,
                "rating": data.rating,
                "comment": data.comment,
                "tags": data.tags,
                "showName": data.showName,
            },
        )
    except UniqueViolationError:
        # Another request reviewed the same session between the check and here.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=ALREADY_REVIEWED)
    await recompute_therapist_rating(db, session.therapistId)
    return review_response(review)


@router.put("/{review_id}", response_model=ReviewResponse)
async def edit_review(
    review_id: str,
    data: ReviewUpdate,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    _patient_only(current_user)

    review = await db.review.find_unique(where={"id": review_id})
    if not review or review.patientId != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

    now = utc_now()
    if not can_edit(review, now):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The edit window for this review has closed",
        )

    changes = data.model_dump(include=data.model_fields_set)
    updated = await update_review(db, review_id, {**changes, "editedAt": now})
    await recompute_therapist_rating(db, review.therapistId)
    return review_response(updated, now)


@router.get("", response_model=ReviewListResponse)
async def list_my_reviews(
    pagination: PaginationParams = Depends(pagination_params),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    reviews, total = await get_reviews_for_patient(
        db, current_user.id, **pagination
    )
    now = utc_now()
    return ReviewListResponse(
        reviews=[review_response(r, now) for r in reviews],
        total=total,
    )
