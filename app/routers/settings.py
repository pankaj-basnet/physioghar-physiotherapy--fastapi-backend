import json

from fastapi import APIRouter, Depends, HTTPException, status
from prisma import Prisma

from app import get_current_user, get_db
from app.deps import get_admin_user
from app.models.settings import (
    CurrenciesPayload,
    DesignTokensPayload,
    PaymentMethodsPayload,
    PlatformFeePayload,
    RefundPolicyPayload,
)
from app.services.activity_log import log_admin_activity
from app.services.refund_policy import get_refund_policy, set_refund_policy
from app.services.platform_fee import (
    get_platform_fee_percent,
    set_platform_fee_percent,
)
from app.services.payment_methods import (
    PAYMENT_METHODS_KEY,
    load_payment_methods,
    prepare_method_list,
)
from app.services.payments import all_gateways, is_payable_method
from app.services.settings import get_setting, upsert_setting

router = APIRouter(prefix="/settings", tags=["Settings"])

DESIGN_TOKENS_KEY = "design-tokens"
CURRENCIES_KEY = "currencies"


@router.get("/design-tokens")
async def read_design_tokens(db: Prisma = Depends(get_db)):
    row = await get_setting(db, DESIGN_TOKENS_KEY)
    if not row:
        return {"tokens": None}
    return {"tokens": json.loads(row.jsonValue)}


@router.put("/design-tokens")
async def write_design_tokens(
    body: DesignTokensPayload,
    _admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    await upsert_setting(db, DESIGN_TOKENS_KEY, body.tokens)
    return {"ok": True}


@router.get("/currencies")
async def read_currencies(db: Prisma = Depends(get_db)):
    row = await get_setting(db, CURRENCIES_KEY)
    if not row:
        return {"currencies": []}
    return {"currencies": json.loads(row.jsonValue)}


@router.put("/currencies")
async def write_currencies(
    body: CurrenciesPayload,
    _admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    data = [c.model_dump() for c in body.currencies]
    await upsert_setting(db, CURRENCIES_KEY, data)
    return {"ok": True}


@router.get("/payment-methods")
async def read_payment_methods(db: Prisma = Depends(get_db)):
    """The methods a patient can pay with right now.

    Only methods an admin has enabled *and* the server can take money through
    (cash, or a configured gateway). "Card", "PayPal" and friends were listed
    here and booked as paid with nothing charged; they stay hidden until a
    real rail exists for them.
    """
    row = await get_setting(db, PAYMENT_METHODS_KEY)
    if not row:
        return {"methods": []}
    methods = json.loads(row.jsonValue)
    return {
        "methods": [
            m for m in methods
            if m.get("enabled", True) and is_payable_method(m.get("id", ""))
        ]
    }


@router.get("/payment-gateways")
async def read_payment_gateways(
    _admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Admin: every configured method with whether it can take money, plus the
    status and capabilities of each gateway. Never returns credentials."""
    row = await get_setting(db, PAYMENT_METHODS_KEY)
    methods = json.loads(row.jsonValue) if row else []
    gateways = [
        {
            "id": key,
            "configured": gw.is_configured(),
            "mode": gw.mode(),
            "currencies": list(gw.currencies),
            "minAmount": float(gw.min_amount),
            "supportsRefund": gw.supports_refund,
            "supportsPartialRefund": gw.supports_partial_refund,
            "supportsWebhook": gw.supports_webhook,
        }
        for key, gw in all_gateways().items()
    ]
    return {
        "methods": [
            {**m, "enabled": m.get("enabled", True),
             "available": is_payable_method(m.get("id", ""))}
            for m in methods
        ],
        "gateways": gateways,
    }


@router.put("/payment-methods")
async def write_payment_methods(
    body: PaymentMethodsPayload,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    try:
        data = prepare_method_list(
            [m.model_dump() for m in body.methods],
            await load_payment_methods(db),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    await upsert_setting(db, PAYMENT_METHODS_KEY, data)
    await log_admin_activity(
        db,
        admin.id,
        "UPDATE_PAYMENT_METHODS",
        "Setting",
        PAYMENT_METHODS_KEY,
        {"enabled": [m["id"] for m in data if m["enabled"]], "order": [m["id"] for m in data]},
    )
    return {"ok": True}


@router.get("/platform-fee")
async def read_platform_fee(db: Prisma = Depends(get_db)):
    """The fee every checkout shows and the booking route charges.

    Public: a patient sees it before signing in, on the price of a session.
    """
    return {"percent": await get_platform_fee_percent(db)}


@router.put("/platform-fee")
async def write_platform_fee(
    body: PlatformFeePayload,
    _admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    return {"percent": await set_platform_fee_percent(db, body.percent)}


@router.get("/refund-policy")
async def read_refund_policy(db: Prisma = Depends(get_db)):
    """Public: patients see the rules before they book or cancel."""
    return await get_refund_policy(db)


@router.put("/refund-policy")
async def write_refund_policy(
    body: RefundPolicyPayload,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    saved = await set_refund_policy(db, body.model_dump())
    await log_admin_activity(
        db, admin.id, "UPDATE_REFUND_POLICY", "Setting", "refund-policy", saved
    )
    return saved
