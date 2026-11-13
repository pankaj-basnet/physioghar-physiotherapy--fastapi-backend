"""Public referral endpoints: the signup form's live code check.

No auth: the person typing the code has no account yet. Rate limited per
client (`/api/v1/referrals/*` in app/rate_limit/config.py) so codes cannot be
enumerated cheaply. The answer reveals only a short name ("Asha R.") and role,
which the code's owner chose to share by handing the code out.
"""
from typing import Literal

from fastapi import APIRouter, Depends, Query
from prisma import Prisma

from app import get_db
from app.models.points import ReferralCodeCheck
from app.services.names import short_name
from app.services.points import get_config
from app.services.referrals import check_referral_code, role_name

router = APIRouter(prefix="/referrals", tags=["Referrals"])


@router.get("/validate/{code}", response_model=ReferralCodeCheck)
async def validate_referral_code(
    code: str,
    role: Literal["PATIENT", "THERAPIST"] = Query(
        "PATIENT", description="The role of the account being created."
    ),
    db: Prisma = Depends(get_db),
):
    """Would this code be accepted for a new `role` account?

    Always 200; `valid` says. Self-referral is not checked here (there is no
    email yet) -- signup applies the full rules and silently drops a refused
    code rather than failing the signup.
    """
    referrer, reason = await check_referral_code(db, code, referee_role=role)
    if referrer is None:
        return ReferralCodeCheck(valid=False, reason=reason or "NOT_FOUND")

    benefit_amount = None
    benefit = None
    if role == "PATIENT":
        config = await get_config(db)
        discount = int(config.get("refereeDiscountNpr") or 0)
        if discount > 0:
            benefit_amount = discount
            benefit = f"Rs {discount:,} off your first visit"

    return ReferralCodeCheck(
        valid=True,
        referrerName=short_name(referrer.name),
        referrerRole=role_name(referrer.role),
        benefitAmount=benefit_amount,
        benefit=benefit,
    )
