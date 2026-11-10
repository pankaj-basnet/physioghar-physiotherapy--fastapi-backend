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
from app.services.points import get_config as get_points_config, redeem
from app.services.session_lifecycle import after_status_change
from app.services.payments.gateway import CANCELLED as _CANCELLED, FAILED as _FAILED, REFUNDED as _REFUNDED
from app.services.cash_payments import is_cash
from app.services.payments import COMPLETED as PAYMENT_COMPLETED
from app.services.payments import CANCELLED as PAYMENT_CANCELLED
from app.services.payments import FAILED as PAYMENT_FAILED
from app.services.payments import PENDING as PAYMENT_PENDING
from app.services.session import get_session, is_slot_booked

router = APIRouter(prefix="/payments", tags=["Payments"])

#: The only values Payment.status may hold. Every revenue figure sums
#: "COMPLETED"; an admin tool writing "Paid" made a settled payment vanish
#: from all of them.
VALID_PAYMENT_STATUSES = {"PENDING", "COMPLETED", _FAILED, _CANCELLED, _REFUNDED}


# ── Booking flow ─────────────────────────────────────────────────────────────


async def _session_price_npr(db: Prisma, therapist_id: str, fallback: float) -> float:
    """The session fee in rupees: the therapist's own price.

    Every amount the server stores and charges is NPR -- eSewa and Khalti take
    rupees, and every report reads Session.fee and Payment.amount as rupees.
    The client's fee (which the web sent in the patient's display currency)
    is no longer used for money at all: a converted USD figure stored as
    rupees let a Rs 1,500 visit be paid with Rs 12.
    """
    therapist = await db.therapist.find_unique(where={"id": therapist_id})
    price = getattr(therapist, "price", None) if therapist else None
    if isinstance(price, (int, float)) and price > 0:
        return float(price)
    return float(fallback)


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

    # The price is the therapist's and the platform fee the admin's setting:
    # neither is taken on the client's word, and both are rupees.
    session_fee = await _session_price_npr(db, data.therapistId, data.fee)
    platform_fee = platform_fee_for(session_fee, await get_platform_fee_percent(db))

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
        "fee": session_fee,
        "familyMemberId": data.familyMemberId,
        "notes": data.notes,
        "healthCondition": data.healthCondition,
        "bookingFor": data.bookingFor,
        "hasPrescription": data.hasPrescription,
        "prescriptionUrl": data.prescriptionUrl,
        "recipientName": data.recipientName,
        "recipientPhone": data.recipientPhone,
        "recipientAddress": data.recipientAddress,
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

    # Points come off the session fee, before anything is charged. A refusal
    # (not enough points, over the cap) undoes the booking it was part of.
    discount = 0.0
    if data.pointsToUse > 0:
        row, error = await redeem(
            db, current_user.id, data.pointsToUse, session_id=session["id"], fee=session_fee
        )
        if error:
            await update_session(db, session["id"], {"status": "CANCELLED"})
            await after_status_change(db, session["id"], "CANCELLED")
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
        config = await get_points_config(db)
        discount = min(data.pointsToUse * float(config["pointToNpr"]), session_fee)

    amount = max(session_fee - discount, 0.0) + platform_fee

    payment = await create_payment(
        db,
        {
            "userId": current_user.id,
            "amount": amount,
            "method": method.upper(),
            "sessionId": session["id"],
            "currency": "NPR",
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
                f"Cash on visit booked — Rs {amount:,.0f} "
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
                f"Payment of Rs {amount:,.0f} "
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
            await after_status_change(db, session["id"], "CANCELLED")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            )
        except GatewayError as exc:
            await update_session(db, session["id"], {"status": "CANCELLED"})
            await after_status_change(db, session["id"], "CANCELLED")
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
    if not held or not held.get("id"):
        return None
    if held.get("status") == "SCHEDULED":
        return None  # already promoted -- a repeated confirm
    if held.get("status") != "PENDING_HOLD":
        # The money arrived for a booking that no longer exists (the hold
        # expired, or the patient cancelled it before paying). The payment is
        # real and stays COMPLETED; what is owed is a refund, and it used to
        # be reported as a plain success with no booking behind it.
        from app.services.notification import log_admin_notification

        await log_admin_notification(
            db,
            category="refund",
            message=(
                f"Payment {payment.id} settled for session {held['id']}, "
                f"which is {held.get('status')}; refund required."
            ),
            action_type="refund",
            action_id=payment.id,
        )
        return "REFUND_REQUIRED"
    if await is_slot_booked(
        db,
        held["therapistId"],
        held["date"],
        held["time"],
        exclude_session_id=held["id"],
    ):
        await update_session(db, held["id"], {"status": "CANCELLED"})
        await after_status_change(db, held["id"], "CANCELLED")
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


async def _release_hold_after_failure(db, payment):
    """Free a tentative slot the moment its gateway payment fails or cancels.

    A PENDING_HOLD never locks the slot (see `is_slot_booked` and the partial
    unique index), but leaving it until the 20-minute sweep means the patient's
    session list keeps a ghost booking and any reader that does not know to
    exclude holds could still treat the time as taken. Cancelling it now makes
    the release immediate and unambiguous: the slot is booked on success only.
    """
    if not payment.sessionId:
        return
    held = await get_session(db, payment.sessionId)
    if not held or held.get("status") != "PENDING_HOLD":
        return
    await update_session(db, held["id"], {"status": "CANCELLED"})
    await after_status_change(db, held["id"], "CANCELLED")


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

    # A failed or cancelled gateway payment frees its tentative slot at once,
    # so a failure never leaves the time looking booked.
    if new_status in (PAYMENT_FAILED, PAYMENT_CANCELLED):
        await _release_hold_after_failure(db, payment)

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
        if promote_result in ("CONFLICT", "REFUND_REQUIRED"):
            return PaymentConfirmResponse(
                payment=PaymentResponse.model_validate(payment),
                result=promote_result,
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
    # A payment can only be attached to the caller's own booking. Any session
    # id used to be accepted, and settling that session then counted it.
    if data.sessionId and current_user.role != Role.ADMIN:
        owned = await db.session.find_unique(where={"id": data.sessionId})
        if not owned or owned.patientId != current_user.id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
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
    new_status = (new_status or "").upper()
    if new_status not in VALID_PAYMENT_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="status must be one of " + ", ".join(sorted(VALID_PAYMENT_STATUSES)),
        )
    updated = await update_payment(db, payment_id, {"status": new_status})
    if new_status == PAYMENT_COMPLETED:
        await _promote_hold_after_payment(db, updated, background_tasks)
    return PaymentResponse.model_validate(updated)