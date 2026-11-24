from fastapi import APIRouter, Depends, Header, HTTPException, status
from prisma import Prisma

from app.models.points import (
    RedeemEarningsRequest,
    RedeemEarningsResponse,
    RedemptionLevel,
    RedemptionOptionsResponse,
    RewardCatalogPayload,
    TherapistCreditSummaryResponse,
)
from app.services import rewards
from app.services.points import award_verified_referrals_for, referee_from_key
from app.services.points_cashout import redeem_for_earnings, redemption_levels
from app.services.referrals import (
    ensure_referral_code,
    referral_link,
    role_name,
    share_message,
)

from app import (
    ApplyPointsRequest,
    ApplyPointsResponse,
    PaginationParams,
    PointBalanceResponse,
    PointGrantRequest,
    PointGrantResponse,
    PointTransactionListResponse,
    PointTransactionResponse,
    PointsConfig,
    ReferralEntry,
    ReferralSummaryResponse,
    get_admin_user,
    get_balance,
    get_config,
    get_current_user,
    get_current_user_lenient,
    get_db,
    get_or_404,
    grant,
    list_transactions,
    mature_pending,
    pagination_params,
    redeem,
    save_config,
)

router = APIRouter(prefix="/points", tags=["Points"])


@router.get("/me", response_model=PointBalanceResponse)
async def my_points(
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    # Held awards mature on read: a balance is only observed when someone
    # looks, so there is nothing for a scheduler to do.
    if role_name(current_user.role) == "THERAPIST":
        await award_verified_referrals_for(db, current_user.id)
    await mature_pending(db, current_user.id)
    totals = await get_balance(db, current_user.id)
    config = await get_config(db)
    return PointBalanceResponse(**totals, pointToNpr=float(config["pointToNpr"]))

@router.get("/me/credits", response_model=TherapistCreditSummaryResponse)
async def therapist_credit_summary(
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if role_name(current_user.role) != "THERAPIST":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only therapists can view therapist credits.",
        )

    from app.services.therapist_credits import get_therapist_credit_summary

    summary = await get_therapist_credit_summary(db, current_user.id)
    return TherapistCreditSummaryResponse(**summary)


@router.get("/me/transactions", response_model=PointTransactionListResponse)
async def my_transactions(
    pagination: PaginationParams = Depends(pagination_params),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    items, total = await list_transactions(db, current_user.id, **pagination)
    return PointTransactionListResponse(
        transactions=[PointTransactionResponse.model_validate(i) for i in items],
        total=total,
    )


@router.get("/me/referrals", response_model=ReferralSummaryResponse)
async def my_referrals(
    current_user=Depends(get_current_user_lenient),
    db: Prisma = Depends(get_db),
):
    """Code, link and the history list, for both roles.

    Every referral pays points. A therapist earns them when a referred
    physiotherapist is verified or a referred patient books; a patient when a
    referred patient books. Booking points stay pending until a visit is done.

    A referred therapist who is verified shows VERIFIED while the points are
    held, then REWARDED once the hold has elapsed (held awards mature here, on
    read, exactly as they do on `GET /points/me`).
    """
    config = await get_config(db)
    code = await ensure_referral_code(db, current_user)
    is_therapist = role_name(current_user.role) == "THERAPIST"
    if is_therapist:
        await award_verified_referrals_for(db, current_user.id)
    # Without this a verified referral stayed on its held state after the hold
    # had elapsed, until the user happened to open their balance.
    await mature_pending(db, current_user.id)

    referred = await db.user.find_many(
        where={"referredById": current_user.id}, order={"createdAt": "desc"}
    )
    rows = await db.pointtransaction.find_many(
        where={
            "userId": current_user.id,
            "type": "REFERRAL_EARN",
            "idempotencyKey": {"startswith": "referral:"},
        },
        order={"createdAt": "asc"},
    ) if referred else []

    # The live award per referee wins over an older reversed one.
    by_referee: dict = {}
    for row in rows or []:
        referee_id = referee_from_key(row.idempotencyKey)
        if referee_id is None:
            continue
        current = by_referee.get(referee_id)
        if current is None or current.status == "REVERSED" or row.status != "REVERSED":
            by_referee[referee_id] = row

    entries = [_entry(user, by_referee.get(user.id)) for user in referred]
    total_earned = sum(
        r.delta for r in rows or [] if r.status in ("PENDING", "AVAILABLE") and r.delta > 0
    )
    if is_therapist:
        awards = {
            "THERAPIST": int(config["referralAwardTherapistRefersTherapist"]),
            "PATIENT": int(config["referralAwardTherapistRefersPatient"]),
        }
        # The figure their screen advertises is the therapist-to-therapist tier.
        headline = awards["THERAPIST"]
    else:
        awards = {"PATIENT": int(config["referralAwardPatientReferrer"])}
        headline = awards["PATIENT"]

    link = referral_link(code)
    return ReferralSummaryResponse(
        code=code,
        link=link,
        awardPoints=headline,
        rewardType="POINTS",
        awards=awards,
        refereeDiscount=int(config.get("refereeDiscountNpr") or 0),
        totalEarned=total_earned,
        shareMessage=share_message(config, current_user.role, code=code, link=link),
        redemptionLevels=redemption_levels(config) if is_therapist else [],
        referrals=entries,
    )


def _no_reward_state(user) -> str:
    """Where a referral stands before any reward row exists."""
    status = role_name(getattr(user, "status", None) or "APPROVED")
    if status == "PENDING":
        return "APPLIED"  # a referred therapist awaiting verification
    if status == "REJECTED":
        return "INACTIVE"
    if _is_verified_therapist(user):
        # Verified, with no award row (zero amount or a cap): "waiting for a
        # first session" would be wrong for someone who has no session to wait for.
        return "VERIFIED"
    return "JOINED"


def _is_verified_therapist(user) -> bool:
    return (
        role_name(getattr(user, "role", None)) == "THERAPIST"
        and role_name(getattr(user, "status", None) or "APPROVED") == "APPROVED"
    )


def _entry(user, row) -> ReferralEntry:
    if row is None:
        state, points = _no_reward_state(user), None
    elif row.status == "PENDING":
        # A referred therapist's award is only ever made on verification, so a
        # held one on a verified therapist is "Verified", not a bare "Pending".
        state = "VERIFIED" if _is_verified_therapist(user) else "PENDING"
        points = row.delta
    elif row.status == "REVERSED":
        # Taken back (booking cancelled, account suspended). They can still
        # qualify again, so show where they stand now.
        state, points = _no_reward_state(user), None
        if state == "JOINED":
            state = "REVERSED"
    else:
        state, points = "REWARDED", row.delta
    return ReferralEntry(
        id=user.id,
        name=user.name,
        state=state,
        points=points,
        role=role_name(user.role),
        joinedAt=user.createdAt,
    )


# -- Therapists: points into earnings ---------------------------------------


@router.get("/me/redemption", response_model=RedemptionOptionsResponse)
async def my_redemption_options(
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """The levels a therapist can redeem, and which they can afford now."""
    if role_name(current_user.role) != "THERAPIST":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    await award_verified_referrals_for(db, current_user.id)
    await mature_pending(db, current_user.id)
    balance = (await get_balance(db, current_user.id))["balance"]
    config = await get_config(db)
    return RedemptionOptionsResponse(
        balance=balance,
        levels=[
            RedemptionLevel(**level, affordable=balance >= level["points"])
            for level in redemption_levels(config)
        ],
    )


@router.post(
    "/me/redeem-earnings",
    response_model=RedeemEarningsResponse,
    status_code=status.HTTP_201_CREATED,
)
async def redeem_into_earnings(
    data: RedeemEarningsRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=100),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Redeem one level: the points leave, the rupees join earnings at once
    and are withdrawn with a normal payout request."""
    if role_name(current_user.role) != "THERAPIST":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    result, error = await redeem_for_earnings(
        db, current_user, data.points, idempotency_key=idempotency_key
    )
    if error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
    return RedeemEarningsResponse(**result)


@router.post("/sessions/{session_id}/apply", response_model=ApplyPointsResponse)
async def apply_to_session(
    session_id: str,
    data: ApplyPointsRequest,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Spend points against one of the caller's own bookings."""
    session = await get_or_404(db, "session", session_id)
    if session.patientId != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    row, error = await redeem(
        db, current_user.id, data.points, session_id=session_id, fee=session.fee
    )
    if error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)

    config = await get_config(db)
    discount = data.points * float(config["pointToNpr"])
    return ApplyPointsResponse(
        pointsApplied=data.points,
        discountAmount=discount,
        # Gross fee, unchanged: the therapist is paid in full and the platform
        # funds the discount.
        sessionFee=session.fee,
        payable=max(session.fee - discount, 0.0),
    )


# -- Admin ------------------------------------------------------------------


@router.post("/admin/grant", response_model=PointGrantResponse)
async def admin_grant(
    data: PointGrantRequest,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Manual or bulk grant -- how a festival bonus is run.

    Deliberately not a campaign engine: a segment builder with scheduling is
    weeks of work for something run a few times a year.
    """
    granted = skipped = 0
    for user_id in data.userIds:
        row = await grant(
            db,
            user_id,
            delta=data.amount,
            type="PROMO_GRANT",
            status="AVAILABLE",
            reason=data.reason,
            ref_type="ADMIN",
            expires_at=data.expiresAt,
        )
        if row:
            granted += 1
        else:
            skipped += 1
    return PointGrantResponse(granted=granted, skipped=skipped)


@router.get("/admin/config")
async def read_config(_=Depends(get_admin_user), db: Prisma = Depends(get_db)):
    return await get_config(db)


@router.put("/admin/config")
async def write_config(
    data: PointsConfig,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return await save_config(db, data.model_dump(exclude_unset=True))


# -- Rewards catalogue and vouchers -----------------------------------------


def _voucher_payload(voucher) -> dict:
    return {
        "id": voucher.id,
        "code": voucher.code,
        "rewardId": voucher.rewardId,
        "title": voucher.title,
        "scope": voucher.scope,
        "kind": voucher.kind,
        "value": voucher.value,
        "expiresAt": voucher.expiresAt,
    }


@router.get("/rewards")
async def list_rewards(
    _user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """What points can buy. A reward switched off is not listed."""
    catalog = await rewards.get_catalog(db)
    return {"rewards": [r for r in catalog if r.get("enabled", True)]}


@router.post("/rewards/{reward_id}/redeem", status_code=status.HTTP_201_CREATED)
async def redeem_reward(
    reward_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    voucher, balance, error = await rewards.redeem_reward(db, current_user.id, reward_id)
    if error:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
    return {"voucher": _voucher_payload(voucher), "balance": balance}


@router.get("/me/vouchers")
async def my_vouchers(
    scope: str | None = None,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    vouchers = await rewards.list_vouchers(db, current_user.id, scope)
    return {"vouchers": [_voucher_payload(v) for v in vouchers]}


@router.get("/admin/rewards")
async def read_rewards_catalog(_admin=Depends(get_admin_user), db: Prisma = Depends(get_db)):
    return {"rewards": await rewards.get_catalog(db)}


@router.put("/admin/rewards")
async def write_rewards_catalog(
    body: RewardCatalogPayload,
    _admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    items = [item.model_dump() for item in body.rewards]
    return {"rewards": await rewards.save_catalog(db, items)}
