from types import SimpleNamespace

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, status
from prisma import Prisma
from prisma.enums import Role

from app import (
    BookingPaymentRequest,
    BookingPaymentResponse,
    GatewayConfigError,
    GatewayError,
    GatewayInitiationResponse,
    InvalidTransition,
    PaginationParams,
    PaymentConfirmRequest,
    PaymentConfirmResponse,
    PaymentCreate,
    PaymentListResponse,
    PaymentResponse,
    PaymentRetryResponse,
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
    is_gateway_method,
    is_payable_method,
    normalize_method,
    notify_payment_received,
    notify_session_booked,
    pagination_params,
    transition_payment,
    update_session,
)
from app.models.refund import PatientRefundClaim, PayoutDetails
from app.routers.consent import require_booking_consent
from app.services.patient import missing_booking_fields, profile_incomplete_detail
from app.services.payment_methods import is_method_enabled
from app.services.prescriptions import is_own_prescription_url
from app.services.rewards import (
    FREE_SESSION,
    SCOPE_SESSION,
    claim_voucher,
    find_usable_voucher,
    voucher_discount,
)
from app.services.platform_fee import get_platform_fee_percent, platform_fee_for
from app.services.points import award_referral_for_booking, get_config as get_points_config, redeem
from app.services.service_area_check import ServiceAreaError, outside_area_detail
from app.services.session import PATIENT_CONFLICT, PATIENT_CONFLICT_MESSAGE
from app.services.session_lifecycle import after_status_change
from app.services.cash_payments import is_cash
from app.services.payments import COMPLETED as PAYMENT_COMPLETED
from app.services.payments import PENDING as PAYMENT_PENDING
from app.services.payments import events as payment_events
from app.services.payments.booking import promote_hold_after_payment
from app.services.payments.gateway import GatewayUnsupported
from app.services.payments.money import gateway_total, quantize, to_decimal
from app.services.payments.reconciliation import reconcile
from app.services.payments.service import (
    find_attempt_by_reference,
    lookup_with_provider,
    process_verification,
    resolve_callback_payment,
    start_attempt,
    verify_with_provider,
)
from app.services.payments.state import ALL_STATUSES, CAPTURED_STATUSES, status_of
from app.services.payments.refunds import RefundError, execute_refund
from app.services.refund import (
    claim_windows,
    file_patient_claim,
    patient_case_view,
    set_payout_details,
)
from app.services.session import get_session

router = APIRouter(prefix="/payments", tags=["Payments"])

#: The only values Payment.status may hold. Every revenue figure sums
#: "COMPLETED"; an admin tool writing "Paid" made a settled payment vanish
#: from all of them.
VALID_PAYMENT_STATUSES = set(ALL_STATUSES)

_SLOT_TAKEN = "That time slot was just booked — please choose another."


def _booked_notifier(background_tasks: BackgroundTasks, db):
    """How a settled payment announces its booking from a request: in the
    background, so the notification can never cost the patient the booking."""

    def notify(session_id: str):
        background_tasks.add_task(notify_session_booked, db, session_id)

    return notify


def _initiation_response(initiation) -> GatewayInitiationResponse:
    return GatewayInitiationResponse(
        type=initiation.type,
        url=initiation.url,
        formFields=initiation.form_fields,
        expiresAt=initiation.expires_at,
    )


def _customer(user) -> dict:
    return {"name": user.name, "email": user.email, "phone": user.phone}


def _gateway_http_error(exc: Exception) -> HTTPException:
    if isinstance(exc, GatewayConfigError):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Payment gateway error: {exc}"
    )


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


async def _cancel_booking(db, session_id: str) -> None:
    await update_session(db, session_id, {"status": "CANCELLED"})
    await after_status_change(db, session_id, "CANCELLED")


async def _replay_idempotent_booking(db, payment, current_user):
    """A retried POST /process with the same Idempotency-Key: hand back the
    booking it already made instead of making a second one. A gateway
    payment still waiting on its hold gets a fresh checkout attempt."""
    session = await get_session(db, payment.sessionId) if payment.sessionId else None
    if not session or not session.get("id"):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This request was already processed.",
        )
    initiation = None
    if (
        is_gateway_method(payment.method)
        and status_of(payment) == PAYMENT_PENDING
        and session.get("status") == "PENDING_HOLD"
    ):
        gateway = get_gateway(payment.method)
        try:
            initiation = _initiation_response(
                await start_attempt(db, payment, gateway, {"customer": _customer(current_user)})
            )
        except (GatewayConfigError, GatewayError) as exc:
            raise _gateway_http_error(exc)
        payment = await get_payment(db, payment.id)
    return BookingPaymentResponse(
        session=SessionPaymentResponse.model_validate(session),
        payment=PaymentResponse.model_validate(payment),
        initiation=initiation,
    )


@router.post(
    "/process",
    response_model=BookingPaymentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def process_booking_payment(
    data: BookingPaymentRequest,
    background_tasks: BackgroundTasks,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=64),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    if current_user.role != Role.PATIENT:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)

    method = normalize_method(data.paymentMethod)
    # Only cash and configured gateways can take money. Every other method
    # ("card", "paypal", "connectips", ...) used to settle as COMPLETED on the
    # spot with nothing charged.
    if not is_payable_method(method) or not await is_method_enabled(db, method):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{data.paymentMethod} is not available. Please choose another payment method.",
        )
    if data.prescriptionUrl and not is_own_prescription_url(
        data.prescriptionUrl, current_user.id
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="That prescription could not be attached. Please upload it again.",
        )
    is_gateway = is_gateway_method(method)
    gateway = get_gateway(method)

    if idempotency_key:
        previous = await db.payment.find_first(
            where={"userId": current_user.id, "idempotencyKey": idempotency_key}
        )
        if previous:
            return await _replay_idempotent_booking(db, previous, current_user)

    missing = await missing_booking_fields(db, current_user)
    if missing:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=profile_incomplete_detail(missing),
        )
    await require_booking_consent(db, current_user, data.familyMemberId)

    voucher = None
    if data.voucherCode:
        if data.pointsToUse > 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Use either points or a voucher on a booking, not both.",
            )
        voucher = await find_usable_voucher(db, current_user.id, data.voucherCode, SCOPE_SESSION)
        if voucher is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That voucher cannot be used on this booking.",
            )

    # Opportunistic sweep of abandoned gateway holds.
    await expire_stale_pending_holds(db)

    # The price is the therapist's and the platform fee the admin's setting:
    # neither is taken on the client's word, and both are rupees.
    session_fee = await _session_price_npr(db, data.therapistId, data.fee)
    platform_fee = quantize(
        platform_fee_for(session_fee, await get_platform_fee_percent(db))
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
        "allowOutsideArea": data.allowOutsideArea,
        "fee": session_fee,
        "familyMemberId": data.familyMemberId,
        "notes": data.notes,
        "healthCondition": data.healthCondition,
        "prescriptionUrl": data.prescriptionUrl,
        "prescriptionFileName": data.prescriptionFileName,
        "careRecipientName": data.careRecipientName,
        "careRecipientPhone": data.careRecipientPhone,
    }
    # Gateway bookings start as a PENDING_HOLD — the slot is NOT considered
    # booked until the payment is actually confirmed (see confirm_payment).
    # Cash is immediately final, so the session is SCHEDULED at once.
    if is_gateway:
        session_data["status"] = "PENDING_HOLD"

    try:
        session = await create_session(db, session_data)
    except ServiceAreaError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=outside_area_detail(),
        )
    except ValueError as e:
        if str(e) == "CONFLICT":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_SLOT_TAKEN)
        if str(e) == PATIENT_CONFLICT:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=PATIENT_CONFLICT_MESSAGE
            )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    # Points come off the session fee, before anything is charged. A refusal
    # (not enough points, over the cap) undoes the booking it was part of.
    fee = to_decimal(session_fee)
    discount = to_decimal(0)
    if data.pointsToUse > 0:
        row, error = await redeem(
            db, current_user.id, data.pointsToUse, session_id=session["id"], fee=session_fee
        )
        if error:
            await _cancel_booking(db, session["id"])
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=error)
        config = await get_points_config(db)
        discount = min(data.pointsToUse * to_decimal(config["pointToNpr"]), fee)

    if voucher:
        if not await claim_voucher(db, voucher.id, "SESSION", session["id"]):
            await _cancel_booking(db, session["id"])
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="That voucher has already been used."
            )
        discount = to_decimal(voucher_discount(voucher, session_fee))
        if voucher.kind == FREE_SESSION:
            platform_fee = to_decimal(0)

    # Whole rupees, rounded half-up once, here: what is stored is exactly what
    # the gateway is asked to charge and later verified against.
    amount = gateway_total(max(fee - discount, to_decimal(0)) + platform_fee)

    if is_gateway and amount == 0:
        # Nothing to charge (points covered it all): no gateway hand-off.
        is_gateway = False
        await update_session(db, session["id"], {"status": "SCHEDULED"})
        session = await get_session(db, session["id"]) or session
        await award_referral_for_booking(
            db, SimpleNamespace(id=session["id"], patientId=current_user.id)
        )
    elif is_gateway and amount < gateway.min_amount:
        await _cancel_booking(db, session["id"])
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"{data.paymentMethod} needs at least Rs {gateway.min_amount:,.0f}. "
                "Please choose another payment method."
            ),
        )

    payment_data = {
        "userId": current_user.id,
        "amount": amount,
        "method": method.upper(),
        "sessionId": session["id"],
        "currency": "NPR",
        "platformFee": platform_fee,
        "paymentType": data.paymentType,
        # Card details and client-claimed references are not taken from
        # the browser any more: a gateway sets transactionRef itself.
        "transactionRef": "ZERO-AMOUNT" if amount == 0 else None,
        "walletMobile": data.walletMobile,
        "billingCountry": data.billingCountry,
        "provider": gateway.name if is_gateway else "manual",
        "idempotencyKey": idempotency_key,
        # Gateway payments are PENDING until the provider confirms them.
        # Cash is PENDING too: it is collected at the visit, and becomes
        # COMPLETED when the visit is marked complete.
        "status": PAYMENT_COMPLETED if amount == 0 else PAYMENT_PENDING,
    }
    try:
        payment = await create_payment(db, payment_data)
    except Exception as exc:
        if type(exc).__name__ != "UniqueViolationError" or not idempotency_key:
            raise
        # Two first requests with the same key both looked up "no payment";
        # the unique index decided the winner. Do not leave our duplicate
        # session behind, and hand back exactly what the winner created.
        previous = await db.payment.find_first(
            where={"userId": current_user.id, "idempotencyKey": idempotency_key}
        )
        if previous is None:
            raise
        await _cancel_booking(db, session["id"])
        return await _replay_idempotent_booking(db, previous, current_user)

    if is_cash(method) and amount > 0:
        from app.services.notification import log_admin_notification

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

    initiation = None
    if is_gateway:
        try:
            initiation = _initiation_response(
                await start_attempt(db, payment, gateway, {"customer": _customer(current_user)})
            )
            # The gateway may have updated payment (e.g. Khalti storing pidx in
            # transactionRef). Re-read so the response is consistent.
            payment = await get_payment(db, payment.id)
        except (GatewayConfigError, GatewayError) as exc:
            # Never silently mark the booking as paid. The tentative hold is
            # cancelled, so the slot is never leaked as booked.
            await _cancel_booking(db, session["id"])
            raise _gateway_http_error(exc)

    # The booking and the receipt are two different pieces of news: one says a
    # therapist is coming, the other that the money left. Both are backgrounded
    # so neither can cost the patient their confirmed booking.
    if not is_gateway:
        # A gateway booking is only "booked" once the payment is confirmed;
        # the session notification fires when the payment settles.
        background_tasks.add_task(notify_session_booked, db, session["id"])
    # Only money that has actually moved. A cash booking -- and a gateway
    # hold not yet paid -- must not tell the patient "payment received".
    if status_of(payment) == PAYMENT_COMPLETED and amount > 0:
        background_tasks.add_task(notify_payment_received, db, payment.id)

    return BookingPaymentResponse(
        session=SessionPaymentResponse.model_validate(session),
        payment=PaymentResponse.model_validate(payment),
        initiation=initiation,
    )


@router.post("/{payment_id}/retry", response_model=PaymentRetryResponse)
async def retry_payment(
    payment_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Start a new checkout for a gateway payment that is still waiting.

    Same payment, same booking hold: retrying can never create a second
    booking or a second payment. Once the payment has failed or the hold has
    been released, the patient books again instead.
    """
    payment = await get_or_404(db, "payment", payment_id)
    if current_user.role != Role.ADMIN and payment.userId != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
    if not is_gateway_method(payment.method):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Only online payments can be retried."
        )
    if status_of(payment) != PAYMENT_PENDING:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"This payment is {status_of(payment).lower()} and cannot be retried.",
        )
    session = await get_session(db, payment.sessionId) if payment.sessionId else None
    if not session or session.get("status") != "PENDING_HOLD":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This booking has expired — please book again.",
        )
    if not await is_method_enabled(db, payment.method):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This payment method is no longer available — please book again.",
        )
    gateway = get_gateway(payment.method)
    try:
        initiation = await start_attempt(
            db, payment, gateway, {"customer": _customer(current_user)}
        )
    except (GatewayConfigError, GatewayError) as exc:
        raise _gateway_http_error(exc)
    payment = await get_payment(db, payment.id)
    return PaymentRetryResponse(
        payment=PaymentResponse.model_validate(payment),
        initiation=_initiation_response(initiation),
    )


# ── Confirm / callbacks ──────────────────────────────────────────────────────


@router.post(
    "/{payment_id}/confirm",
    response_model=PaymentConfirmResponse,
)
async def confirm_payment(
    payment_id: str,
    data: PaymentConfirmRequest,
    # Required: settling a hold backgrounds the "your therapist is coming"
    # notification through this.
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Owner-authenticated verification, kept for existing clients. The web
    callback route uses the public POST /payments/callback/{provider}."""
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
    if status_of(payment) == PAYMENT_COMPLETED:
        return PaymentConfirmResponse(
            payment=PaymentResponse.model_validate(payment),
            result="already_completed",
        )

    gateway = get_gateway(payment.method)
    ref = gateway.callback_reference(data.params)
    attempt = await find_attempt_by_reference(db, gateway.name, ref) if ref else None
    if attempt is not None and attempt.paymentId != payment.id:
        attempt = None  # another payment's attempt: verify() rejects the mismatch
    elif attempt is None and not ref:
        attempt = await db.paymentattempt.find_first(
            where={"paymentId": payment.id}, order={"attemptNo": "desc"}
        )

    try:
        if ref:
            verification = await verify_with_provider(db, payment, gateway, data.params, attempt)
        else:
            # No callback parameters: the app is recovering an interrupted
            # checkout and has no signed blob to forward. Ask the provider
            # server-to-server using the attempt we issued; treating empty
            # params as a callback would fail eSewa payments that succeeded.
            verification = await lookup_with_provider(db, payment, gateway, attempt)
            if verification.status != PAYMENT_COMPLETED:
                # A refresh is not a callback. "NOT_FOUND"/"PENDING" can be a
                # wallet still settling; it must not cancel the hold. Let
                # reconciliation ask again with an explicit verdict.
                return PaymentConfirmResponse(
                    payment=PaymentResponse.model_validate(payment),
                    result=PAYMENT_PENDING,
                )
    except (GatewayConfigError, GatewayError, GatewayUnsupported) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Payment gateway error: {exc}",
        )

    payment, result = await process_verification(
        db, payment, gateway, verification,
        source="confirm", actor_id=current_user.id, attempt=attempt,
        notify=_booked_notifier(background_tasks, db),
    )
    return PaymentConfirmResponse(
        payment=PaymentResponse.model_validate(payment),
        result=result,
    )


@router.post("/callback/{provider}", response_model=PaymentConfirmResponse)
async def gateway_callback(
    provider: str,
    data: PaymentConfirmRequest,
    background_tasks: BackgroundTasks,
    db: Prisma = Depends(get_db),
):
    """The gateway's redirect parameters, forwarded by the web callback route.

    Public on purpose: a patient who comes back in another browser, the app's
    webview or with an expired session must still have their payment
    verified. Nothing here takes the caller's word for anything -- the
    callback has to name an attempt we issued (and, for eSewa, carry a valid
    signature) before the provider is asked, and only the provider's answer
    changes the payment. Every callback is persisted first; a replay is
    recognised and cannot run the follow-ups twice.
    """
    gateway = get_gateway(provider)
    if gateway.name in ("manual", "unsupported"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown payment provider")
    if not gateway.is_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"{gateway.name} is not configured",
        )

    params = data.params or {}
    payment, attempt = await resolve_callback_payment(db, gateway, params)
    authentic = gateway.callback_is_authentic(params)
    event, is_new = await payment_events.record_event(
        db, provider=gateway.name, event_type="callback", payload=params,
        payment_id=getattr(payment, "id", None), signature_valid=authentic,
    )
    if payment is None:
        await payment_events.finish_event(db, event, payment_events.IGNORED, "unknown reference")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
    if not authentic:
        await payment_events.finish_event(db, event, payment_events.IGNORED, "bad signature")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid callback")

    # A replay of a callback for a payment that has already settled: nothing
    # to verify, nothing to repeat.
    if not is_new and status_of(payment) in CAPTURED_STATUSES:
        return PaymentConfirmResponse(
            payment=PaymentResponse.model_validate(payment), result="already_completed"
        )

    try:
        verification = await verify_with_provider(db, payment, gateway, params, attempt)
    except (GatewayConfigError, GatewayError) as exc:
        await payment_events.finish_event(db, event, payment_events.FAILED, str(exc))
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Payment gateway error: {exc}",
        )

    payment, result = await process_verification(
        db, payment, gateway, verification,
        source="callback", attempt=attempt,
        notify=_booked_notifier(background_tasks, db),
    )
    await payment_events.finish_event(db, event, payment_events.PROCESSED)
    return PaymentConfirmResponse(
        payment=PaymentResponse.model_validate(payment), result=result,
    )


@router.post("/webhooks/stripe")
async def stripe_webhook():
    """Reserved for Stripe's signed webhook. Stripe is not enabled (merchant
    eligibility pending), so events are refused rather than half-handled;
    Stripe retries a non-2xx delivery for up to three days."""
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Stripe is not enabled"
    )


@router.post("/reconcile")
async def reconcile_payments(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Admin: re-check unsettled gateway payments with their providers now
    (also run on a schedule by scripts/reconcile-payments.py)."""

    async def notify(session_id: str):
        await notify_session_booked(db, session_id)

    return await reconcile(db, notify=notify)


@router.get("/{payment_id}/status", response_model=PaymentResponse)
async def get_payment_status(
    payment_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Return the current stored status of a payment. Client-side polling
    hits this after redirecting back from the gateway; the actual server-side
    verification happens via the callback (or confirm).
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
    current_user=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Admin: record a payment made outside the booking flow.

    Patients pay through POST /payments/process. This route used to accept
    any amount and method from any user, and a patient-created "cash" row on
    their own booking became revenue when the visit was completed. The row
    starts PENDING; settling it goes through PUT /payments/{id}/status and
    the state machine.
    """
    payer_id = current_user.id
    if data.sessionId:
        session = await db.session.find_unique(where={"id": data.sessionId})
        if not session:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found")
        payer_id = session.patientId
    payment = await create_payment(
        db,
        {
            "userId": payer_id,
            "amount": quantize(data.amount, data.currency),
            "method": data.method,
            "sessionId": data.sessionId,
            "currency": data.currency,
            "platformFee": quantize(data.platformFee, data.currency),
            "paymentType": data.paymentType,
            "transactionRef": data.transactionRef,
            "walletMobile": data.walletMobile,
            "billingCountry": data.billingCountry,
            "provider": "manual",
            "status": PAYMENT_PENDING,
        },
    )
    return PaymentResponse.model_validate(payment)


# ── Listing / read ───────────────────────────────────────────────────────────


async def _with_therapy_details(db: Prisma, payments: list) -> list[PaymentResponse]:
    from app.services.payment import therapy_details

    details = await therapy_details(db, payments)
    windows = await claim_windows(db, payments)
    return [
        PaymentResponse.model_validate(p).model_copy(
            update={**details.get(p.id, {}), **windows.get(p.id, {})}
        )
        for p in payments
    ]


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
        payments=await _with_therapy_details(db, payments),
        total=total,
    )


@router.get("/refunds/mine")
async def list_my_refunds(
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """The caller's refund cases and where each one is (Pending, Processing,
    Completed, ...), so a patient can follow their money back."""
    rows = await db.refund.find_many(
        where={"patientId": current_user.id},
        order={"createdAt": "desc"},
        take=100,
        include={"transactions": True},
    )
    return {"items": [patient_case_view(r) for r in rows or []]}


@router.put("/refunds/{refund_id}/payout-details")
async def submit_refund_payout_details(
    refund_id: str,
    data: PayoutDetails,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """A patient says which of their wallets to send an approved refund to.
    The payout then joins the admins' queue."""
    await set_payout_details(db, refund_id, data.model_dump(), patient_id=current_user.id)
    try:
        await execute_refund(db, refund_id, actor_id=current_user.id)
    except RefundError as exc:
        raise HTTPException(status_code=exc.code, detail=str(exc))
    refund = await db.refund.find_unique(
        where={"id": refund_id}, include={"transactions": True}
    )
    return patient_case_view(refund)


@router.post("/refunds", status_code=status.HTTP_201_CREATED)
async def claim_refund(
    data: PatientRefundClaim,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """A patient claims a refund on one of their own payments. The server
    works out the amount; an admin decides, as for any other case."""
    if current_user.role != Role.PATIENT:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    refund = await file_patient_claim(db, current_user.id, data.model_dump())

    from app.services.notification import log_admin_notification
    from app.services.notification_events import notify_refund_opened

    background_tasks.add_task(
        notify_refund_opened, db, refund.id,
        patient_user_id=current_user.id, amount=refund.amount,
    )
    background_tasks.add_task(
        log_admin_notification, db,
        category="refund",
        message=f"Refund claimed on payment {data.paymentId}",
        action_type="refund",
        action_id=refund.id,
    )
    return patient_case_view(refund)


@router.get("/{payment_id}", response_model=PaymentResponse)
async def get_payment_by_id(
    payment_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    payment = await get_or_404(db, "payment", payment_id)
    if current_user.role != Role.ADMIN and payment.userId != current_user.id:
        raise HTTPException(status_code=404, detail="Payment not found")
    return (await _with_therapy_details(db, [payment]))[0]


# ── Admin ────────────────────────────────────────────────────────────────────


@router.put("/{payment_id}/status", response_model=PaymentResponse)
async def update_payment_status(
    payment_id: str,
    new_status: str,
    background_tasks: BackgroundTasks,
    reason: str | None = None,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Admin override, within the state machine: e.g. marking cash received,
    or recording a refund made in a merchant panel. Every change is audited."""
    existing = await get_or_404(db, "payment", payment_id)
    new_status = (new_status or "").upper()
    if new_status not in VALID_PAYMENT_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="status must be one of " + ", ".join(sorted(VALID_PAYMENT_STATUSES)),
        )
    try:
        updated, changed = await transition_payment(
            db, existing, new_status, source="admin",
            actor_id=getattr(admin, "id", None), detail=reason or "admin status update",
        )
    except InvalidTransition as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if changed and new_status == PAYMENT_COMPLETED:
        await promote_hold_after_payment(db, updated, _booked_notifier(background_tasks, db))
    return PaymentResponse.model_validate(updated)
