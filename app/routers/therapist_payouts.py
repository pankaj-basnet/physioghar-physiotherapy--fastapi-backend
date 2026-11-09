from fastapi import APIRouter, Depends
from prisma import Prisma

from app import get_db
from app.config import settings
from app.deps import get_payout_therapist
from app.models.payout import (
    EarningsSummary,
    MonthlyEarnings,
    PayoutLimits,
    money,
    payout_out,
)
from app.services.payouts import load_earnings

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
        totalEarned=money(balance.total_earned),
        withdrawn=money(balance.withdrawn),
        inProgress=money(balance.in_progress),
        onHold=money(balance.on_hold),
        holdDays=settings.payout_hold_days,
        limits=PayoutLimits(min=settings.payout_min_npr, max=settings.payout_max_npr),
        monthly=[
            MonthlyEarnings(month=m.month, amount=money(m.amount), partial=m.partial)
            for m in balance.monthly
        ],
        recentPayouts=[payout_out(r) for r in requests[:RECENT_PAYOUTS]],
    )
