from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from prisma import Prisma
from prisma.enums import Role

from app import (
    PackageCreate,
    PackageListResponse,
    PackageResponse,
    PackageUpdate,
    create_package,
    delete_package,
    get_admin_user,
    get_package,
    get_packages,
    get_db,
    get_or_404,
    pagination_params,
    update_package,
)
from app.deps import get_current_user
from app.media import first_photo_url, thumb_url
from app.models.package import (
    PackageCancelResponse,
    PackageCartRequest,
    PackageCartUpdate,
    PackageCheckoutRequest,
    PackageCheckoutResponse,
    PackagePurchaseListResponse,
    PackagePurchaseResponse,
    PackageScheduleOptions,
    PackageScheduleRequest,
    TherapistChoice,
    TherapistChoiceList,
)
from app.models.payment import GatewayInitiationResponse, PaymentResponse
from app.routers.consent import require_booking_consent
from app.services import package_purchase as purchases
from app.services import rewards
from app.services.activity_log import log_admin_activity
from app.services.cash_payments import is_cash
from app.services.notification_events import notify_session_booked
from app.services.payment import create_payment, get_payment
from app.services.payment_methods import is_method_enabled
from app.services.payments import (
    COMPLETED as PAYMENT_COMPLETED,
    PENDING as PAYMENT_PENDING,
    GatewayConfigError,
    GatewayError,
    get_gateway,
    is_gateway_method,
    is_payable_method,
    normalize_method,
)
from app.services.payments.money import gateway_total, quantize, to_decimal
from app.services.payments.service import start_attempt
from app.services.platform_fee import get_platform_fee_percent, platform_fee_for
from app.services.service_area_check import ServiceAreaError, outside_area_detail

router = APIRouter(prefix="/packages", tags=["Packages"])


def _patient(current_user=Depends(get_current_user)):
    if current_user.role != Role.PATIENT:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN)
    return current_user


def _purchase_response(purchase) -> PackagePurchaseResponse:
    sessions = sorted(purchase.sessions or [], key=lambda s: (s.date, s.time))
    therapist = getattr(purchase, "therapist", None)
    return PackagePurchaseResponse(
        **{
            field: getattr(purchase, field)
            for field in (
                "id", "packageId", "packageName", "weeks", "sessionsTotal",
                "sessionsPerWeek", "price", "discount", "amount", "status",
                "paymentId", "paymentMethod", "voucherCode", "voucherTitle",
                "holdExpiresAt", "purchasedAt", "expiresAt", "therapistId", "startDate",
                "endDate", "visitTime",
            )
        },
        weekdays=purchase.weekdays or [],
        therapistName=therapist.name if therapist else None,
        sessionsToSchedule=purchases.schedulable_count(purchase),
        sessionsCompleted=sum(1 for s in sessions if str(s.status) == "COMPLETED"),
        sessions=[
            {"id": s.id, "date": s.date, "time": s.time, "status": str(s.status)}
            for s in sessions
        ],
    )


async def _owned(db: Prisma, user, purchase_id: str):
    purchase = await purchases.find_owned(db, user.id, purchase_id)
    if purchase is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Package not found")
    return purchase


def _gateway_error(exc: Exception) -> HTTPException:
    if isinstance(exc, GatewayConfigError):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY, detail=f"Payment gateway error: {exc}"
    )


# ── A patient's own packages ─────────────────────────────────────────────────


@router.get("/me/cart", response_model=PackagePurchaseResponse | None)
async def read_cart(user=Depends(_patient), db: Prisma = Depends(get_db)):
    cart = await purchases.get_cart(db, user.id)
    return _purchase_response(cart) if cart else None


@router.post("/me/cart", response_model=PackagePurchaseResponse, status_code=status.HTTP_201_CREATED)
async def add_to_cart(
    data: PackageCartRequest, user=Depends(_patient), db: Prisma = Depends(get_db)
):
    try:
        purchase = await purchases.add_to_cart(db, user.id, data.packageId, data.weeks)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return _purchase_response(purchase)


@router.put("/me/cart/{purchase_id}", response_model=PackagePurchaseResponse)
async def change_cart_duration(
    purchase_id: str,
    data: PackageCartUpdate,
    user=Depends(_patient),
    db: Prisma = Depends(get_db),
):
    purchase = await _owned(db, user, purchase_id)
    if purchase.status != purchases.CART:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This package is already being paid for.")
    try:
        updated = await purchases.change_cart_duration(db, purchase, data.weeks)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return _purchase_response(updated)


@router.delete("/me/cart/{purchase_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_from_cart(
    purchase_id: str, user=Depends(_patient), db: Prisma = Depends(get_db)
):
    purchase = await _owned(db, user, purchase_id)
    if purchase.status != purchases.CART:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This package is already being paid for.")
    await db.packagepurchase.delete(where={"id": purchase.id})


@router.get("/me/purchases", response_model=PackagePurchaseListResponse)
async def my_purchases(user=Depends(_patient), db: Prisma = Depends(get_db)):
    await purchases.expire_stale_holds(db)
    await purchases.expire_overdue_packages(db)
    rows = await purchases.list_purchases(db, user.id)
    return PackagePurchaseListResponse(purchases=[_purchase_response(p) for p in rows])


@router.get("/me/purchases/{purchase_id}", response_model=PackagePurchaseResponse)
async def my_purchase(purchase_id: str, user=Depends(_patient), db: Prisma = Depends(get_db)):
    return _purchase_response(await _owned(db, user, purchase_id))


@router.post("/me/purchases/{purchase_id}/checkout", response_model=PackageCheckoutResponse)
async def checkout(
    purchase_id: str,
    data: PackageCheckoutRequest,
    user=Depends(_patient),
    db: Prisma = Depends(get_db),
):
    await require_booking_consent(db, user)
    method = normalize_method(data.paymentMethod)
    if not is_payable_method(method) or not await is_method_enabled(db, method):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{data.paymentMethod} is not available. Please choose another payment method.",
        )

    purchase = await _owned(db, user, purchase_id)
    if purchase.status == purchases.PENDING_PAYMENT:
        # A retry from a closed or stale checkout replaces the earlier attempt.
        await purchases.cancel_pending_payment(db, purchase)
        purchase = await _owned(db, user, purchase_id)
    if purchase.status != purchases.CART:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This package has already been purchased.")

    voucher = None
    if data.voucherCode:
        voucher = await rewards.find_usable_voucher(db, user.id, data.voucherCode, rewards.SCOPE_PACKAGE)
        if voucher is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="That voucher cannot be used on this package.",
            )
        if not await rewards.claim_voucher(db, voucher.id, purchases.VOUCHER_REF, purchase.id):
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="That voucher has already been used.")

    discount = rewards.voucher_discount(voucher, purchase.price) if voucher else 0
    amount = gateway_total(to_decimal(purchase.price - discount))
    is_gateway = is_gateway_method(method) and amount > 0
    gateway = get_gateway(method)

    if is_gateway and amount < gateway.min_amount:
        await rewards.release_vouchers(db, purchases.VOUCHER_REF, purchase.id)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{data.paymentMethod} needs at least Rs {gateway.min_amount:,.0f}. Please choose another payment method.",
        )

    percent = await get_platform_fee_percent(db)
    payment = await create_payment(
        db,
        {
            "userId": user.id,
            "amount": amount,
            "method": method.upper(),
            "packagePurchaseId": purchase.id,
            "currency": "NPR",
            "platformFee": quantize(platform_fee_for(float(amount), percent)),
            "paymentType": "nepal",
            "transactionRef": "ZERO-AMOUNT" if amount == 0 else None,
            "provider": gateway.name if is_gateway else "manual",
            "status": PAYMENT_COMPLETED if amount == 0 else PAYMENT_PENDING,
        },
    )

    now = datetime.now(timezone.utc)
    await db.packagepurchase.update(
        where={"id": purchase.id},
        data={
            "status": purchases.PENDING_PAYMENT if is_gateway else purchases.ACTIVE,
            "paymentId": payment.id,
            "paymentMethod": method.upper(),
            "discount": discount,
            "amount": int(amount),
            "voucherCode": voucher.code if voucher else None,
            "voucherTitle": voucher.title if voucher else None,
            "holdExpiresAt": now + timedelta(minutes=purchases.HOLD_MINUTES) if is_gateway else None,
            **(
                {"purchasedAt": None, "expiresAt": None}
                if is_gateway
                else await purchases.paid_fields(db, purchase, now)
            ),
        },
    )

    initiation = None
    if is_gateway:
        try:
            started = await start_attempt(
                db,
                payment,
                gateway,
                {
                    "customer": {"name": user.name, "email": user.email, "phone": user.phone},
                    "description": purchase.packageName,
                },
            )
        except (GatewayConfigError, GatewayError) as exc:
            await purchases.cancel_pending_payment(db, await _owned(db, user, purchase_id))
            raise _gateway_error(exc)
        initiation = GatewayInitiationResponse(
            type=started.type,
            url=started.url,
            formFields=started.form_fields,
            expiresAt=started.expires_at,
        )
        payment = await get_payment(db, payment.id)

    return PackageCheckoutResponse(
        purchase=_purchase_response(await _owned(db, user, purchase_id)),
        payment=PaymentResponse.model_validate(payment),
        initiation=initiation,
    )


@router.post("/me/purchases/{purchase_id}/cancel-payment", response_model=PackagePurchaseResponse)
async def cancel_payment(purchase_id: str, user=Depends(_patient), db: Prisma = Depends(get_db)):
    purchase = await _owned(db, user, purchase_id)
    if purchase.status == purchases.PENDING_PAYMENT:
        await purchases.cancel_pending_payment(db, purchase)
    return _purchase_response(await _owned(db, user, purchase_id))


@router.get("/me/purchases/{purchase_id}/therapists", response_model=TherapistChoiceList)
async def therapist_choices(
    purchase_id: str, user=Depends(_patient), db: Prisma = Depends(get_db)
):
    purchase = await _owned(db, user, purchase_id)
    specialties = await purchases.package_specialties(db, purchase)
    choices = []
    for t in await purchases.bookable_therapists(db, specialties):
        summary = await purchases.availability_summary(db, t.id)
        if summary["days"]:
            choices.append(
                TherapistChoice(
                    id=t.id, name=t.name, specialty=t.specialty, city=t.city,
                    rating=t.rating, reviews=t.reviews, experience=t.experience,
                    photo=thumb_url(first_photo_url(t.mediaUrls)),
                    **summary,
                )
            )
    return TherapistChoiceList(therapists=choices)


def _parse_start(raw: str) -> date:
    try:
        start = date.fromisoformat(raw)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid start date")
    if start < datetime.now(timezone.utc).date():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Choose a start date from today onwards.")
    return start


def _check_weekdays(weekdays: list[str]) -> None:
    if len(set(weekdays)) != len(weekdays) or any(d not in purchases.WEEKDAYS for d in weekdays):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid visit days")


@router.get("/me/purchases/{purchase_id}/schedule-options", response_model=PackageScheduleOptions)
async def schedule_options(
    purchase_id: str,
    startDate: str = Query(pattern=r"^\d{4}-\d{2}-\d{2}$"),
    weekdays: str = Query(min_length=3, max_length=40),
    therapistId: str | None = Query(default=None, max_length=64),
    user=Depends(_patient),
    db: Prisma = Depends(get_db),
):
    purchase = await _owned(db, user, purchase_id)
    days = weekdays.split(",")
    _check_weekdays(days)
    try:
        return await purchases.schedule_options(
            db, purchase, therapistId, _parse_start(startDate), days
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/me/purchases/{purchase_id}/schedule", response_model=PackagePurchaseResponse)
async def schedule(
    purchase_id: str,
    data: PackageScheduleRequest,
    background_tasks: BackgroundTasks,
    user=Depends(_patient),
    db: Prisma = Depends(get_db),
):
    purchase = await _owned(db, user, purchase_id)
    _check_weekdays(data.weekdays)
    try:
        updated, created = await purchases.schedule_visits(
            db,
            purchase,
            therapist_id=data.therapistId,
            start=_parse_start(data.startDate),
            weekdays=data.weekdays,
            time=data.time,
            address=data.address,
            landmark=data.landmark,
            health_condition=data.healthCondition,
            allow_outside_area=data.allowOutsideArea,
        )
    except ServiceAreaError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=outside_area_detail(),
        )
    except purchases.SlotUnavailable:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That time is no longer free on every visit day. Please choose another.",
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    # One notice for the whole schedule, not one per visit.
    background_tasks.add_task(notify_session_booked, db, created[0])
    return _purchase_response(updated)


# ── Catalogue ────────────────────────────────────────────────────────────────


@router.get("", response_model=PackageListResponse)
async def list_packages(
    pagination: dict = Depends(pagination_params),
    db: Prisma = Depends(get_db),
):
    packages, total = await get_packages(db, **pagination)
    return PackageListResponse(
        packages=[PackageResponse.model_validate(p) for p in packages],
        total=total,
    )


@router.get("/manage", response_model=PackageListResponse)
async def list_all_packages(
    pagination: dict = Depends(pagination_params),
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    """Admin: the whole catalogue, including packages hidden from patients."""
    packages, total = await get_packages(db, active_only=False, **pagination)
    return PackageListResponse(
        packages=[PackageResponse.model_validate(p) for p in packages],
        total=total,
    )


@router.get("/{package_id}", response_model=PackageResponse)
async def get_package_by_id(package_id: str, db: Prisma = Depends(get_db)):
    package = await get_or_404(db, "package", package_id)
    return PackageResponse.model_validate(package)


@router.post("/purchases/{purchase_id}/cancel", response_model=PackageCancelResponse)
async def cancel_purchase(
    purchase_id: str, admin=Depends(get_admin_user), db: Prisma = Depends(get_db)
):
    """Admin: end an active package. Visits not yet started are called off and
    a refund case opens for the paid share of every visit not completed."""
    purchase = await purchases.find_purchase(db, purchase_id)
    if purchase is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Package not found")
    try:
        result = await purchases.cancel_package(db, purchase, actor_id=admin.id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    await log_admin_activity(
        db, admin.id, "CANCEL_PACKAGE", "PackagePurchase", purchase_id,
        {"refundId": result["refundId"], "refundAmount": result["refundAmount"]},
    )
    return result


@router.post("", response_model=PackageResponse, status_code=status.HTTP_201_CREATED)
async def create_new_package(
    data: PackageCreate, _=Depends(get_admin_user), db: Prisma = Depends(get_db)
):
    package = await create_package(db, data.model_dump())
    return PackageResponse.model_validate(package)


@router.put("/{package_id}", response_model=PackageResponse)
async def update_package_by_id(
    package_id: str,
    data: PackageUpdate,
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    await get_or_404(db, "package", package_id)
    updated = await update_package(db, package_id, data.model_dump(exclude_none=True))
    return PackageResponse.model_validate(updated)


@router.delete("/{package_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_package_by_id(
    package_id: str, _=Depends(get_admin_user), db: Prisma = Depends(get_db)
):
    await get_or_404(db, "package", package_id)
    await delete_package(db, package_id)
