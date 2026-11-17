from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from prisma import Prisma

from app import get_db
from app.config import settings
from app.deps import get_payout_therapist
from app.models.payout import (
    EarningsSummary,
    MonthlyEarnings,
    PayoutCounts,
    PayoutDetail,
    PayoutLimits,
    PayoutList,
    PayoutOut,
    PayoutRequestCreate,
    TimelineStep,
    money,
    payout_fields,
    payout_out,
)
from app.services.payouts import (
    create_request,
    load_earnings,
    page_payouts,
    payout_counts,
    payout_timeline,
)

router = APIRouter(prefix="/therapist", tags=["Therapist Payouts"])

RECENT_PAYOUTS = 3


@router.get("/earnings/summary", response_model=EarningsSummary)
async def get_earnings_summary(
    therapist=Depends(get_payout_therapist),
    db: Prisma = Depends(get_db),
):
    """What the therapist has earned, what she can withdraw and the last six months."""
    balance, requests = await load_earnings(db, therapist.id)
    return EarningsSummary(
        available=money(balance.available),
        totalEarned=money(balance.total_earned + balance.cash_earned),
        withdrawn=money(balance.withdrawn),
        inProgress=money(balance.in_progress),
        onHold=money(balance.on_hold),
        bonusEarned=money(balance.bonus_earned),
        bonusOnHold=money(balance.bonus_on_hold),
        cashEarned=money(balance.cash_earned),
        holdDays=settings.payout_hold_days,
        limits=PayoutLimits(min=settings.payout_min_npr, max=settings.payout_max_npr),
        monthly=[
            MonthlyEarnings(
                month=m.month,
                amount=money(m.amount),
                partial=m.partial,
                bonus=money(m.bonus),
                cash=money(m.cash),
            )
            for m in balance.monthly
        ],
        recentPayouts=[payout_out(r) for r in requests[:RECENT_PAYOUTS]],
    )


@router.post("/payouts", response_model=PayoutOut, status_code=status.HTTP_201_CREATED)
async def request_payout(
    data: PayoutRequestCreate,
    response: Response,
    therapist=Depends(get_payout_therapist),
    db: Prisma = Depends(get_db),
):
    """Ask to withdraw money; the amount is set aside until the payout team decides.

    Sending the same `idempotencyKey` again returns the first request with a 200.
    """
    request, created = await create_request(
        db,
        therapist,
        amount=data.amount,
        account_id=data.accountId,
        idempotency_key=data.idempotencyKey,
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return payout_out(request)


@router.get("/payouts", response_model=PayoutList)
async def list_payouts(
    status_filter: Literal["ALL", "IN_PROGRESS", "PAID", "REJECTED"] = Query(
        "ALL", alias="status"
    ),
    limit: int = Query(20, ge=1, le=100),
    cursor: str | None = None,
    therapist=Depends(get_payout_therapist),
    db: Prisma = Depends(get_db),
):
    """The therapist's payout history, newest first, with a count per filter tab."""
    balance, requests = await load_earnings(db, therapist.id)
    try:
        page, next_cursor = page_payouts(requests, status_filter, limit, cursor)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc))
    return PayoutList(
        items=[payout_out(r) for r in page],
        counts=PayoutCounts(**payout_counts(requests)),
        totalPaidOut=money(balance.withdrawn),
        available=money(balance.available),
        nextCursor=next_cursor,
    )


@router.get("/payouts/{payout_id}", response_model=PayoutDetail)
async def get_payout(
    payout_id: str,
    therapist=Depends(get_payout_therapist),
    db: Prisma = Depends(get_db),
):
    """One of the therapist's payouts with its progress timeline."""
    request = await db.payoutrequest.find_first(
        where={"id": payout_id, "therapistId": therapist.id}
    )
    if not request:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    return PayoutDetail(
        **payout_fields(request),
        timeline=[TimelineStep(**step) for step in payout_timeline(request)],
    )
