from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from prisma import Prisma
from prisma.enums import Role

from app import (
    BookingPaymentRequest,
    BookingPaymentResponse,
    GatewayConfigError,
    GatewayError,
    GatewayInitiationResponse,
    PaginationParams,
    PaymentConfirmRequest,
    PaymentConfirmResponse,
    PaymentCreate,
    PaymentListResponse,
    PaymentResponse,
    SessionPaymentResponse,
    create_payment,
    create_session,
    expire_stale_pending_holds,
    get_admin_user,
    get_all_payments,
    get_current_user,
    get_db,
    get_gateway,
    get_or_404,
    get_payment,
    get_payments_for_user,
    get_therapist_by_user,
    is_gateway_method,
    normalize_method,
    notify_payment_received,
    notify_session_booked,
    pagination_params,
    update_payment,
    update_session,
)
from app.services.platform_fee import get_platform_fee_percent, platform_fee_for
from app.services.cash_payments import is_cash
from app.services.payments import COMPLETED as PAYMENT_COMPLETED
from app.services.payments import CANCELLED as PAYMENT_CANCELLED
from app.services.payments import FAILED as PAYMENT_FAILED
from app.services.payments import PENDING as PAYMENT_PENDING
from app.services.session import get_session, is_slot_booked

router = APIRouter(prefix="/payments", tags=["Payments"])


# ── Booking flow ─────────────────────────────────────────────────────────────


async def _check_session_price(db: Prisma, data) -> None:
    """Refuses a booking whose session fee is not the therapist's price.

    The fee arrives in the request's currency; it is compared with the
    therapist's NPR price at the rate the admin configured for that currency,
    to the nearest unit so rounding on the client cannot trip it.
    """
    import json

    therapist = await db.therapist.find_unique(where={"id": data.therapistId})
    price = getattr(therapist, "price", None) if therapist else None
    if not isinstance(price, (int, float)) or price <= 0:
        return  # no price to check against; create_session vets the therapist
    rate = 1.0
    code = (data.currency or "NPR").upper()
    if code != "NPR":
        row = await db.setting.find_unique(where={"key": "currencies"})
        rates = {}
        if row:
            try:
                rates = {
                    str(c.get("code", "")).upper(): float(c.get("rate", 0))
                    for c in json.loads(row.jsonValue)
                }
            except (ValueError, TypeError, AttributeError):
                rates = {}
        if code not in rates or rates[code] <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported currency: {code}",
            )
        rate = rates[code]
    if abs(float(data.fee) - price * rate) > 1:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The session price has changed — please review it and try again.",
        )


@router.post(
    "/process",
    response_model=BookingPaymentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def process_booking_payment(
    data: BookingPaymentRequest,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role != Role.PATIENT:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    method = normalize_method(data.paymentMethod)
    is_gateway = is_gateway_method(method)

    # Opportunistic sweep of abandoned gateway holds.
    await expire_stale_pending_holds(db)

    # The price is the therapist's, and the platform fee is the admin's
    # setting: neither is taken on the client's word. The web sends the fee in
    # the patient's chosen currency, so the check converts at the configured
    # rate; the platform fee is a percentage of whatever that fee is.
    await _check_session_price(db, data)
    platform_fee = platform_fee_for(
        data.fee, await get_platform_fee_percent(db), data.currency
    )

    session_data = {
        "therapistId": data.therapistId,
        "patientId": current_user.id,
        "date": data.date,
        "time": data.time,
        "type": data.type.upper(),
        "address": data.address,
        "latitude": data.latitude,
        "longitude": data.longitude,
        "landmark": data.landmark,
        "fee": data.fee,
        "familyMemberId": data.familyMemberId,
        "notes": data.notes,
    }
    # Gateway bookings start as a PENDING_HOLD — the slot is NOT considered
    # booked until the payment is actually confirmed (see confirm_payment).
    # Manual methods are immediately final, so the session is SCHEDULED at
    # once (legacy behaviour).
    if is_gateway:
        session_data["status"] = "PENDING_HOLD"

    try:
        session = await create_session(db, session_data)
    except ValueError as e:
        if str(e) == "CONFLICT":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="That time slot was just booked — please choose another.",
            )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    payment = await create_payment(
        db,
        {
            "userId": current_user.id,
            "amount": data.fee + platform_fee,
            "method": method.upper(),
            "sessionId": session["id"],
            "currency": data.currency,
            "platformFee": platform_fee,
            "paymentType": data.paymentType,
            "transactionRef": data.transactionRef,
            "cardLast4": data.cardLast4,
            "walletMobile": data.walletMobile,
            "billingCountry": data.billingCountry,
            # Gateway payments start as PENDING; manual methods are immediately final.
            # Cash is PENDING too: it is collected at the visit, and becomes
            # COMPLETED when the visit is marked complete. Other manual methods
            # keep settling at once.
            "status": (
                PAYMENT_PENDING
                if is_gateway or is_cash(method)
                else PAYMENT_COMPLETED
            ),
        },
    )

    from app.services.notification import log_admin_notification

    if is_cash(method):
        await log_admin_notification(
            db,
            category="payment",
            message=(
                f"Cash on visit booked — Rs {data.fee + platform_fee:,.0f} "
                "to collect at the visit"
            ),
            action_type="payment",
            action_id=payment.id,
        )
    elif not is_gateway:
        # Only log the notification for immediately confirmed (manual) payments.
        # Gateway payments will get notified via the confirm endpoint.
        await log_admin_notification(
            db,
            category="payment",
            message=(
                f"Payment of Rs {data.fee + platform_fee:,.0f} "
                f"processed via {data.paymentMethod}"
            ),
            action_type="payment",
            action_id=payment.id,
        )

    initiation = None
    if is_gateway:
        gateway = get_gateway(method)
        try:
            initiate_payload = await gateway.initiate(
                db,
                payment,
                {
                    "customer": {
                        "name": current_user.name,
                        "email": current_user.email,
                        "phone": current_user.phone,
                    }
                },
            )
            initiation = GatewayInitiationResponse(
                type=initiate_payload.type,
                url=initiate_payload.url,
                formFields=initiate_payload.form_fields,
                expiresAt=initiate_payload.expires_at,
            )
            # The gateway may have updated payment (e.g. Khalti storing pidx in
            # transactionRef). Re-read so the response is consistent.
            payment = await get_payment(db, payment.id)
        except GatewayConfigError as exc:
            # Gateway not configured — let the patient know clearly instead of
            # silently marking the booking as paid. The tentative hold session
            # is cancelled, so the slot is never leaked as booked.
            await update_session(db, session["id"], {"status": "CANCELLED"})
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            )
        except GatewayError as exc:
            await update_session(db, session["id"], {"status": "CANCELLED"})
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Payment gateway error: {exc}",
            )

    # The booking and the receipt are two different pieces of news: one says a
    # therapist is coming, the other that the money left. Both are backgrounded
    # so neither can cost the patient their confirmed booking.
    if not is_gateway:
        # A gateway booking is only "booked" once the payment is confirmed;
        # the session notification fires from confirm_payment at that point.
        background_tasks.add_task(notify_session_booked, db, session["id"])
    # Only money that has actually moved. This used to fire for every booking,
    # so a cash booking -- and a gateway hold not yet paid -- told the patient
    # "payment received".
    if payment.status == PAYMENT_COMPLETED:
        background_tasks.add_task(notify_payment_received, db, payment.id)

    return BookingPaymentResponse(
        session=SessionPaymentResponse.model_validate(session),
        payment=PaymentResponse.model_validate(payment),
        initiation=initiation,
    )


# ── Confirm (webhook / status refresh) ───────────────────────────────────────


async def _promote_hold_after_payment(db, payment, background_tasks):
    """Lift a PENDING_HOLD session to SCHEDULED once its payment is confirmed.

    Returns "CONFLICT" if another patient took the slot while the hold was
    open (the hold is cancelled and an admin refund is flagged); "COMPLETED"
    when the booking is promoted; None if there is nothing pending.
    """
    if not payment.sessionId:
        return None
    held = await get_session(db, payment.sessionId)
    if not held or held.get("status") != "PENDING_HOLD":
        return None
    if await is_slot_booked(
        db,
        held["therapistId"],
        held["date"],
        held["time"],
        exclude_session_id=held["id"],
    ):
        await update_session(db, held["id"], {"status": "CANCELLED"})
        from app.services.notification import log_admin_notification

        await log_admin_notification(
            db,
            category="refund",
            message=(
                f"Payment {payment.id} settled but its time slot was taken — "
                f"session {held['id']} cancelled; refund required."
            ),
            action_type="refund",
            action_id=payment.id,
        )
        return "CONFLICT"
    await update_session(db, held["id"], {"status": "SCHEDULED"})
    background_tasks.add_task(notify_session_booked, db, held["id"])
    return "COMPLETED"


@router.post(
    "/{payment_id}/confirm",
    response_model=PaymentConfirmResponse,
)
async def confirm_payment(
    payment_id: str,
    data: PaymentConfirmRequest,
    # Required: `_promote_hold_after_payment` backgrounds the "your therapist
    # is coming" notification through this. It was missing, so the single
    # branch that matters -- a gateway payment settling -- raised NameError.
    # The money was already taken and marked COMPLETED by then, the patient
    # got a 500, and the PENDING_HOLD was left for the sweep to cancel twenty
    # minutes later. Paid, and no booking.
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    payment = await get_or_404(db, "payment", payment_id)

    if current_user.role != Role.ADMIN and payment.userId != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Payment not found",
        )

    # Cash is settled by the visit being completed, not by the payer saying so:
    # the manual "gateway" verifies anything, so this route would otherwise let
    # a patient mark their own unpaid cash as received.
    if is_cash(payment.method) and current_user.role != Role.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cash is marked received when the visit is completed.",
        )

    # Already settled — confirm is idempotent.
    if payment.status == PAYMENT_COMPLETED:
        return PaymentConfirmResponse(
            payment=PaymentResponse.model_validate(payment),
            result="already_completed",
        )

    gateway = get_gateway(payment.method)
    try:
        verification = await gateway.verify(db, payment, data.params)
    except (GatewayConfigError, GatewayError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Payment gateway error: {exc}",
        )

    new_status = verification.status
    updates: dict = {}
    if verification.ref:
        updates["transactionRef"] = verification.ref
    if payment.status != new_status:
        updates["status"] = new_status

    if updates:
        payment = await update_payment(db, payment.id, updates)

    # Log admin notification only on the first transition to COMPLETED.
    # payment.status reflects the just-applied update, so compare against the
    # target rather than the pre-update value.
    if new_status == PAYMENT_COMPLETED and payment.status == PAYMENT_COMPLETED:
        from app.services.notification import log_admin_notification

        await log_admin_notification(
            db,
            category="payment",
            message=(
                f"Payment {payment.id} completed via {payment.method} "
                f"(Rs {payment.amount:,.0f})"
            ),
            action_type="payment",
            action_id=payment.id,
        )

        # The slot was never locked while the payment was pending — promote the
        # hold to a real booking now, or flag a conflict if the slot got taken.
        promote_result = await _promote_hold_after_payment(
            db, payment, background_tasks
        )
        if promote_result == "CONFLICT":
            return PaymentConfirmResponse(
                payment=PaymentResponse.model_validate(payment),
                result="CONFLICT",
            )

    return PaymentConfirmResponse(
        payment=PaymentResponse.model_validate(payment),
        result=new_status,
    )


@router.get("/{payment_id}/status", response_model=PaymentResponse)
async def get_payment_status(
    payment_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Return the current stored status of a payment. Client-side polling
    hits this after redirecting back from the gateway; the actual server-side
    verification happens via POST /confirm.
    """
    payment = await get_or_404(db, "payment", payment_id)
    if current_user.role != Role.ADMIN and payment.userId != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Payment not found",
        )
    return PaymentResponse.model_validate(payment)


# ── Generic (non-booking) payment ────────────────────────────────────────────


@router.post(
    "",
    response_model=PaymentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def make_payment(
    data: PaymentCreate,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    payment = await create_payment(
        db,
        {
            "userId": current_user.id,
            "amount": data.amount,
            "method": data.method,
            "sessionId": data.sessionId,
            "currency": data.currency,
            "platformFee": data.platformFee,
            "paymentType": data.paymentType,
            "transactionRef": data.transactionRef,
            "cardLast4": data.cardLast4,
            "walletMobile": data.walletMobile,
            "billingCountry": data.billingCountry,
        },
    )
    # Only a settled payment is worth a receipt; this endpoint also records
    # ones that land PENDING.
    if getattr(payment, "status", None) == "COMPLETED":
        background_tasks.add_task(notify_payment_received, db, payment.id)
    return PaymentResponse.model_validate(payment)


# ── Listing / read ───────────────────────────────────────────────────────────


@router.get("", response_model=PaymentListResponse)
async def list_payments(
    pagination: PaginationParams = Depends(pagination_params),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role == Role.ADMIN:
        payments, total = await get_all_payments(db, **pagination)
    else:
        payments, total = await get_payments_for_user(
            db, current_user.id, **pagination
        )
    return PaymentListResponse(
        payments=[PaymentResponse.model_validate(p) for p in payments],
        total=total,
    )


@router.get("/{payment_id}", response_model=PaymentResponse)
async def get_payment_by_id(
    payment_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    payment = await get_or_404(db, "payment", payment_id)
    if current_user.role != Role.ADMIN and payment.userId != current_user.id:
        raise HTTPException(status_code=404, detail="Payment not found")
    return PaymentResponse.model_validate(payment)


# ── Admin ────────────────────────────────────────────────────────────────────


@router.put("/{payment_id}/status", response_model=PaymentResponse)
async def update_payment_status(
    payment_id: str,
    new_status: str,
    background_tasks: BackgroundTasks,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    existing = await get_or_404(db, "payment", payment_id)
    updated = await update_payment(db, payment_id, {"status": new_status})
    if new_status == PAYMENT_COMPLETED:
        await _promote_hold_after_payment(db, updated, background_tasks)
    return PaymentResponse.model_validate(updated)