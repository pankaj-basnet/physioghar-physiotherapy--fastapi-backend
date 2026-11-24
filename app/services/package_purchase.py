"""Buying a therapy package and turning it into scheduled home visits.

A purchase moves CART -> PENDING_PAYMENT -> ACTIVE -> COMPLETED. It goes back to
CART if its gateway payment fails, so the patient can simply try again. Cash is
ACTIVE at once and collected at the first visit, like a cash booking. An admin
can move an ACTIVE purchase to CANCELLED, which refunds its unused visits.

Each paid purchase carries `expiresAt`: the purchase moment plus the package's
`validityMonths`. Once that passes, an ACTIVE purchase becomes EXPIRED. Its
sessions not yet used are forfeited without a refund and visits booked from the
expiry day on are called off (see `expire_overdue_packages`).
"""

import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from prisma import Prisma

from app.services.availability import get_slots_for_range
from app.services.payments.money import quantize, to_decimal
from app.services.rewards import release_vouchers
from app.services.session import (
    PATIENT_CONFLICT,
    PATIENT_CONFLICT_MESSAGE,
    _starts_in_past,
    create_session,
)

logger = logging.getLogger(__name__)

CART = "CART"
PENDING_PAYMENT = "PENDING_PAYMENT"
ACTIVE = "ACTIVE"
COMPLETED = "COMPLETED"
CANCELLED = "CANCELLED"
EXPIRED = "EXPIRED"

DEFAULT_VALIDITY_MONTHS = 2

VOUCHER_REF = "PACKAGE_PURCHASE"
HOLD_MINUTES = 10
# A wallet page can outlive the timer the patient sees; don't pull the hold
# out from under a payment that is still being approved.
SWEEP_GRACE_MINUTES = 10
MAX_CANDIDATE_THERAPISTS = 20

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

_INCLUDE = {"sessions": True, "therapist": True}


class SlotUnavailable(Exception):
    """The chosen time cannot be booked on every visit date."""


def duration_option(package, weeks: int) -> dict | None:
    for option in package.durationOptions or []:
        if int(option.get("weeks", 0)) == weeks:
            return option
    return None


def visit_dates(start: date, weeks: int, weekdays: list[str], count: int) -> list[date]:
    """The next `count` visit days inside the package's window from `start`."""
    wanted = {WEEKDAYS.index(day) for day in weekdays}
    dates: list[date] = []
    for offset in range(weeks * 7):
        day = start + timedelta(days=offset)
        if day.weekday() in wanted:
            dates.append(day)
            if len(dates) == count:
                break
    return dates


def _active_sessions(purchase) -> list:
    return [s for s in (purchase.sessions or []) if str(s.status) != "CANCELLED"]


def remaining_to_schedule(purchase) -> int:
    return max(purchase.sessionsTotal - len(_active_sessions(purchase)), 0)


def add_months(moment: datetime, months: int) -> datetime:
    """`moment` moved on by calendar months, clamped to the month's last day
    (31 Jan + 1 month is 28 or 29 Feb)."""
    index = moment.month - 1 + months
    year, month = moment.year + index // 12, index % 12 + 1
    next_month = date(year + month // 12, month % 12 + 1, 1)
    last_day = (next_month - timedelta(days=1)).day
    return moment.replace(year=year, month=month, day=min(moment.day, last_day))


async def validity_months(db: Prisma, purchase) -> int:
    """The package's validity, or the default once its catalogue row is gone."""
    package_id = getattr(purchase, "packageId", None)
    if package_id:
        package = await db.package.find_unique(where={"id": package_id})
        months = getattr(package, "validityMonths", None) if package else None
        if months:
            return int(months)
    return DEFAULT_VALIDITY_MONTHS


async def paid_fields(db: Prisma, purchase, now: datetime) -> dict:
    """What a purchase gets the moment it is paid for: its purchase time and
    the expiry that follows from it."""
    return {
        "purchasedAt": now,
        "expiresAt": add_months(now, await validity_months(db, purchase)),
    }


def is_past_expiry(purchase, now: datetime | None = None) -> bool:
    expires = getattr(purchase, "expiresAt", None)
    if expires is None:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return expires <= (now or datetime.now(timezone.utc))


def schedulable_count(purchase, now: datetime | None = None) -> int:
    """Sessions the patient can still put dates on: none once it has expired."""
    if purchase.status != ACTIVE or is_past_expiry(purchase, now):
        return 0
    return remaining_to_schedule(purchase)


async def find_owned(db: Prisma, user_id: str, purchase_id: str):
    purchase = await db.packagepurchase.find_unique(where={"id": purchase_id}, include=_INCLUDE)
    return purchase if purchase and purchase.userId == user_id else None


async def add_to_cart(db: Prisma, user_id: str, package_id: str, weeks: int):
    """The cart holds one package; adding another replaces it."""
    package = await db.package.find_unique(where={"id": package_id})
    if package is None or not package.isActive:
        raise ValueError("This package is not available.")
    option = duration_option(package, weeks)
    if option is None:
        raise ValueError("That duration is not available for this package.")
    await db.packagepurchase.delete_many(where={"userId": user_id, "status": CART})
    return await db.packagepurchase.create(
        data={
            "userId": user_id,
            "packageId": package.id,
            "packageName": package.name,
            "weeks": weeks,
            "sessionsTotal": int(option["sessions"]),
            "sessionsPerWeek": int(option["sessionsPerWeek"]),
            "price": int(option["price"]),
            "amount": int(option["price"]),
        },
        include=_INCLUDE,
    )


async def change_cart_duration(db: Prisma, purchase, weeks: int):
    package = await db.package.find_unique(where={"id": purchase.packageId or ""})
    option = duration_option(package, weeks) if package else None
    if option is None:
        raise ValueError("That duration is not available for this package.")
    return await db.packagepurchase.update(
        where={"id": purchase.id},
        data={
            "weeks": weeks,
            "sessionsTotal": int(option["sessions"]),
            "sessionsPerWeek": int(option["sessionsPerWeek"]),
            "price": int(option["price"]),
            "amount": int(option["price"]),
        },
        include=_INCLUDE,
    )


async def get_cart(db: Prisma, user_id: str):
    await expire_stale_holds(db)
    return await db.packagepurchase.find_first(
        where={"userId": user_id, "status": CART},
        include=_INCLUDE,
        order={"createdAt": "desc"},
    )


async def list_purchases(db: Prisma, user_id: str) -> list:
    return await db.packagepurchase.find_many(
        where={"userId": user_id, "status": {"in": [PENDING_PAYMENT, ACTIVE, COMPLETED]}},
        include=_INCLUDE,
        order={"createdAt": "desc"},
    )


# -- What a payment's outcome does to its purchase ---------------------------


async def _back_to_cart(db: Prisma, purchase) -> None:
    await release_vouchers(db, VOUCHER_REF, purchase.id)
    await db.packagepurchase.update(
        where={"id": purchase.id},
        data={
            "status": CART,
            "paymentId": None,
            "paymentMethod": None,
            "holdExpiresAt": None,
            "discount": 0,
            "amount": purchase.price,
            "voucherCode": None,
            "voucherTitle": None,
        },
    )


async def activate_after_payment(db: Prisma, payment, *, strict: bool = False):
    """Returns "COMPLETED", None if already applied, or "REFUND_REQUIRED" when
    the money arrived for a hold that had already been given up."""
    from app.services.payments.booking import open_refund_case

    purchase = await db.packagepurchase.find_unique(where={"id": payment.packagePurchaseId})
    if purchase is None:
        await open_refund_case(
            db, payment, note="Package purchase no longer exists", strict=strict
        )
        return "REFUND_REQUIRED"
    if purchase.paymentId == payment.id and purchase.status in (ACTIVE, COMPLETED):
        return None
    if purchase.paymentId == payment.id and purchase.status == PENDING_PAYMENT:
        await db.packagepurchase.update(
            where={"id": purchase.id},
            data={
                "status": ACTIVE,
                "holdExpiresAt": None,
                **await paid_fields(db, purchase, datetime.now(timezone.utc)),
            },
        )
        return "COMPLETED"
    await open_refund_case(
        db, payment, note="Paid after the package hold had ended", strict=strict
    )
    return "REFUND_REQUIRED"


async def release_after_failure(db: Prisma, payment) -> None:
    purchase = await db.packagepurchase.find_unique(where={"id": payment.packagePurchaseId})
    if purchase and purchase.status == PENDING_PAYMENT and purchase.paymentId == payment.id:
        await _back_to_cart(db, purchase)


async def cancel_pending_payment(db: Prisma, purchase) -> None:
    """Abandon the payment a hold is waiting on, and free the hold."""
    from app.services.payments.gateway import CANCELLED as PAYMENT_CANCELLED
    from app.services.payments.state import InvalidTransition, transition_payment

    payment = (
        await db.payment.find_unique(where={"id": purchase.paymentId})
        if purchase.paymentId
        else None
    )
    if payment is not None:
        try:
            await transition_payment(
                db, payment, PAYMENT_CANCELLED, source="session", detail="package hold released"
            )
        except InvalidTransition:
            logger.info("Payment %s was already settled", payment.id)
            return
    await _back_to_cart(db, purchase)


async def expire_stale_holds(db: Prisma) -> None:
    """Best effort: housekeeping must never fail the request it runs in."""
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=SWEEP_GRACE_MINUTES)
    try:
        stale = await db.packagepurchase.find_many(
            where={"status": PENDING_PAYMENT, "holdExpiresAt": {"lt": cutoff}}
        )
        for purchase in stale or []:
            await cancel_pending_payment(db, purchase)
    except Exception:
        logger.exception("Could not sweep expired package holds")


async def expire_overdue_packages(db: Prisma, now: datetime | None = None) -> int:
    """Close every ACTIVE purchase whose `expiresAt` has passed. Returns how many
    were expired. Never raises: it runs on a timer and inside requests.

    Unused sessions are forfeited, with no refund. Visits booked from the expiry
    day on are called off; earlier ones that were never closed are left for the
    therapist to complete or cancel, since they may well have happened. A cash
    payment still waiting to be collected is cancelled when no visit was ever
    completed, because no money changed hands.
    """
    from app.services.notification_events import (
        notify_package_expired,
        notify_session_cancelled,
    )
    from app.services.payments.gateway import CANCELLED as PAYMENT_CANCELLED
    from app.services.payments.gateway import PENDING as PAYMENT_PENDING
    from app.services.payments.state import InvalidTransition, status_of, transition_payment
    from app.services.session_lifecycle import after_status_change

    now = now or datetime.now(timezone.utc)
    expired = 0
    try:
        overdue = await db.packagepurchase.find_many(
            where={"status": ACTIVE, "expiresAt": {"lte": now}}, include=_INCLUDE
        )
    except Exception:
        logger.exception("Could not look up expired packages")
        return 0

    for purchase in overdue or []:
        try:
            # Compare-and-set, so two sweeps cannot both expire and notify.
            claimed = await db.packagepurchase.update_many(
                where={"id": purchase.id, "status": ACTIVE}, data={"status": EXPIRED}
            )
            if not claimed:
                continue
            expired += 1

            expiry_day = purchase.expiresAt.date()
            visits = purchase.sessions or []
            for visit in visits:
                if _visit_status(visit) not in _CANCELLABLE_VISITS:
                    continue
                if visit.date.date() < expiry_day:
                    continue
                changed = await db.session.update_many(
                    where={"id": visit.id, "status": {"in": _CANCELLABLE_VISITS}},
                    data={"status": "CANCELLED"},
                )
                if changed:
                    await notify_session_cancelled(db, visit.id)
                    await after_status_change(db, visit.id, "CANCELLED")

            completed = sum(1 for v in visits if _visit_status(v) == "COMPLETED")
            if completed == 0 and purchase.paymentId:
                payment = await db.payment.find_unique(where={"id": purchase.paymentId})
                if payment is not None and status_of(payment) == PAYMENT_PENDING:
                    try:
                        await transition_payment(
                            db, payment, PAYMENT_CANCELLED, source="session",
                            detail="package expired before its first visit",
                        )
                    except InvalidTransition:
                        logger.info("Payment %s already moved on", payment.id)

            await notify_package_expired(
                db, purchase, unused=max(purchase.sessionsTotal - completed, 0)
            )
        except Exception:
            logger.exception("Could not expire package purchase %s", purchase.id)
    return expired


async def on_visit_completed(db: Prisma, session) -> list[str]:
    """A package visit finished: collect cash if owed and close a finished
    package. Returns ids of payments that became COMPLETED. Never raises."""
    from app.services.cash_payments import CASH
    from app.services.payments.gateway import COMPLETED as PAYMENT_COMPLETED
    from app.services.payments.gateway import PENDING as PAYMENT_PENDING
    from app.services.payments.state import transition_payment

    settled: list[str] = []
    try:
        purchase_id = session.packagePurchaseId
        pending = await db.payment.find_many(
            where={"packagePurchaseId": purchase_id, "status": PAYMENT_PENDING, "method": CASH}
        )
        for payment in pending or []:
            _, changed = await transition_payment(
                db, payment, PAYMENT_COMPLETED, source="session",
                detail="cash collected at the first package visit",
                data={"transactionRef": "CASH-AT-VISIT", "provider": "manual"},
            )
            if changed:
                settled.append(payment.id)

        purchase = await db.packagepurchase.find_unique(where={"id": purchase_id})
        done = await db.session.count(
            where={"packagePurchaseId": purchase_id, "status": "COMPLETED"}
        )
        if purchase and done >= purchase.sessionsTotal:
            await db.packagepurchase.update(
                where={"id": purchase_id}, data={"status": COMPLETED}
            )
    except Exception:
        logger.exception("Package bookkeeping failed for session %s", session.id)
    return settled


# -- Cancelling a package -------------------------------------------------------


#: Visits that have not started, so cancelling the package can call them off.
_CANCELLABLE_VISITS = ["SCHEDULED", "PENDING_HOLD", "RESCHEDULE_REQUESTED", "DECLINE_REQUESTED"]


def _visit_status(session) -> str:
    return str(getattr(session.status, "value", session.status))


async def find_purchase(db: Prisma, purchase_id: str):
    return await db.packagepurchase.find_unique(where={"id": purchase_id}, include=_INCLUDE)


def unused_share(purchase, payment, completed: int) -> Decimal:
    """What is owed for visits that never happened, less anything already
    returned. Each visit is an equal share of what the patient actually paid."""
    unused = max(purchase.sessionsTotal - completed, 0)
    share = to_decimal(payment.amount) * unused / purchase.sessionsTotal
    return quantize(share - to_decimal(getattr(payment, "amountRefunded", 0) or 0))


async def cancel_package(db: Prisma, purchase, *, actor_id: str | None = None) -> dict:
    """Admin: end an active package. Calls off visits that have not started and
    opens a refund case for the paid share of every visit not completed.

    Raises ValueError when the package cannot be cancelled.
    """
    from app.services.notification_events import notify_session_cancelled
    from app.services.payments.booking import open_refund_case
    from app.services.payments.gateway import CANCELLED as PAYMENT_CANCELLED
    from app.services.payments.gateway import PENDING as PAYMENT_PENDING
    from app.services.payments.state import InvalidTransition, status_of, transition_payment
    from app.services.session_lifecycle import after_status_change

    if purchase.status != ACTIVE:
        raise ValueError("Only an active package can be cancelled.")
    visits = purchase.sessions or []
    if any(_visit_status(v) == "IN_PROGRESS" for v in visits):
        raise ValueError("A visit in this package is in progress. End it first.")

    # Compare-and-set, so two admins cannot both cancel and refund it.
    claimed = await db.packagepurchase.update_many(
        where={"id": purchase.id, "status": ACTIVE}, data={"status": CANCELLED}
    )
    if not claimed:
        raise ValueError("This package has already changed. Please refresh.")

    cancelled = 0
    for visit in visits:
        if _visit_status(visit) not in _CANCELLABLE_VISITS:
            continue
        changed = await db.session.update_many(
            where={"id": visit.id, "status": {"in": _CANCELLABLE_VISITS}},
            data={"status": "CANCELLED"},
        )
        if changed:
            cancelled += 1
            await notify_session_cancelled(db, visit.id, actor_user_id=actor_id)
            await after_status_change(db, visit.id, "CANCELLED")

    completed = sum(1 for v in visits if _visit_status(v) == "COMPLETED")
    payment = (
        await db.payment.find_unique(where={"id": purchase.paymentId})
        if purchase.paymentId
        else None
    )
    refund = None
    if payment is not None and status_of(payment) == PAYMENT_PENDING:
        # Cash not collected yet: nothing to return.
        try:
            await transition_payment(
                db, payment, PAYMENT_CANCELLED, source="admin", actor_id=actor_id,
                detail="package cancelled",
            )
        except InvalidTransition:
            logger.info("Payment %s already moved on; left as it is", payment.id)
    elif payment is not None and status_of(payment) in ("COMPLETED", "PARTIALLY_REFUNDED"):
        unused = max(purchase.sessionsTotal - completed, 0)
        refund = await open_refund_case(
            db,
            payment,
            amount=unused_share(purchase, payment, completed),
            note=f"Package cancelled: {unused} of {purchase.sessionsTotal} visits not completed",
        )
    return {
        "id": purchase.id,
        "status": CANCELLED,
        "visitsCancelled": cancelled,
        "visitsCompleted": completed,
        "refundId": refund.id if refund else None,
        "refundAmount": float(refund.amount) if refund else 0,
    }


# -- Scheduling ---------------------------------------------------------------


async def package_specialties(db: Prisma, purchase) -> list[str]:
    """Specialties qualified for this purchase's package; empty means any therapist."""
    if not purchase.packageId:
        return []
    package = await db.package.find_unique(where={"id": purchase.packageId})
    return [s for s in (getattr(package, "specialties", None) or []) if s.strip()]


async def bookable_therapists(db: Prisma, specialties: list[str] | None = None) -> list:
    where: dict = {"listingType": "BOOKABLE", "user": {"is": {"status": "APPROVED"}}}
    if specialties:
        # Specialty is free text, so match each qualified one case-insensitively.
        where["OR"] = [
            {"specialty": {"equals": s.strip(), "mode": "insensitive"}} for s in specialties
        ]
    return await db.therapist.find_many(
        where=where,
        order={"rating": "desc"},
        take=MAX_CANDIDATE_THERAPISTS,
    )


async def is_eligible_therapist(db: Prisma, purchase, therapist_id: str) -> bool:
    eligible = await bookable_therapists(db, await package_specialties(db, purchase))
    return any(t.id == therapist_id for t in eligible)


async def open_times(db: Prisma, therapist_id: str, dates: list[date]) -> list[str]:
    """Times the therapist has free on every one of these dates."""
    if not dates:
        return []
    grid = await get_slots_for_range(
        db, therapist_id, dates[0].isoformat(), dates[-1].isoformat()
    )
    free_by_date: dict[str, set[str]] = {}
    for slot in grid.get("slots", []):
        if slot.get("status") == "open":
            free_by_date.setdefault(slot["date"], set()).add(slot["time"])
    common = set.intersection(*[free_by_date.get(d.isoformat(), set()) for d in dates])
    first_day = dates[0].isoformat()
    return sorted(t for t in common if not _starts_in_past(first_day, t))


async def availability_summary(db: Prisma, therapist_id: str) -> dict:
    """Which days and hours a therapist is free over the next fortnight."""
    today = datetime.now(timezone.utc).date()
    grid = await get_slots_for_range(
        db, therapist_id, today.isoformat(), (today + timedelta(days=13)).isoformat()
    )
    open_slots = [s for s in grid.get("slots", []) if s.get("status") == "open"]
    days = {WEEKDAYS[date.fromisoformat(s["date"]).weekday()] for s in open_slots}
    times = sorted(s["time"] for s in open_slots)
    return {
        "days": [d for d in WEEKDAYS if d in days],
        "firstTime": times[0] if times else None,
        "lastTime": times[-1] if times else None,
    }


def _check_fits_validity(purchase, dates: list[date]) -> None:
    """Every visit has to fall before the package expires."""
    expires = getattr(purchase, "expiresAt", None)
    if expires is None or not dates:
        return
    if dates[-1] >= expires.date():
        last = (expires.date() - timedelta(days=1)).strftime("%d %b %Y")
        raise ValueError(
            f"Your package is valid until {last}. Choose an earlier start date "
            "so every visit fits."
        )


async def schedule_options(
    db: Prisma, purchase, therapist_id: str | None, start: date, weekdays: list[str]
) -> dict:
    if is_past_expiry(purchase):
        raise ValueError("This package has expired.")
    count = remaining_to_schedule(purchase)
    dates = visit_dates(start, purchase.weeks, weekdays, count)
    _check_fits_validity(purchase, dates)
    if therapist_id:
        if not await is_eligible_therapist(db, purchase, therapist_id):
            raise ValueError("That physiotherapist doesn't deliver this package.")
        times = await open_times(db, therapist_id, dates)
    else:
        found: set[str] = set()
        for therapist in await bookable_therapists(db, await package_specialties(db, purchase)):
            found.update(await open_times(db, therapist.id, dates))
        times = sorted(found)
    return {
        "dates": [d.isoformat() for d in dates],
        "endDate": (start + timedelta(days=purchase.weeks * 7 - 1)).isoformat(),
        "times": times,
    }


async def schedule_visits(
    db: Prisma,
    purchase,
    *,
    therapist_id: str | None,
    start: date,
    weekdays: list[str],
    time: str,
    address: str,
    landmark: str | None,
    health_condition: str | None,
    allow_outside_area: bool = False,
):
    """Book every remaining visit, or none of them."""
    if purchase.status == EXPIRED or is_past_expiry(purchase):
        raise ValueError("This package has expired.")
    if purchase.status != ACTIVE:
        raise ValueError("This package is not ready to be scheduled.")
    count = remaining_to_schedule(purchase)
    if count <= 0:
        raise ValueError("All sessions in this package are already scheduled.")
    if len(weekdays) != purchase.sessionsPerWeek:
        raise ValueError(f"Choose {purchase.sessionsPerWeek} visit days per week.")
    dates = visit_dates(start, purchase.weeks, weekdays, count)
    if len(dates) < count:
        raise ValueError("Those days do not fit every session in this package.")
    _check_fits_validity(purchase, dates)

    if therapist_id:
        # Server-side check: the picker only lists qualified therapists, but the API must too.
        if not await is_eligible_therapist(db, purchase, therapist_id):
            raise ValueError("That physiotherapist doesn't deliver this package.")
        if time not in await open_times(db, therapist_id, dates):
            raise SlotUnavailable()
    else:
        for therapist in await bookable_therapists(db, await package_specialties(db, purchase)):
            if time in await open_times(db, therapist.id, dates):
                therapist_id = therapist.id
                break
        if not therapist_id:
            raise SlotUnavailable()

    # The therapist's rate for the visit: a voucher is the platform's cost and
    # does not reduce what the therapist earns.
    fee = round(purchase.price / purchase.sessionsTotal, 2)
    created: list[str] = []
    try:
        for day in dates:
            session = await create_session(
                db,
                {
                    "therapistId": therapist_id,
                    "patientId": purchase.userId,
                    "date": datetime(day.year, day.month, day.day),
                    "time": time,
                    "type": "HOME_VISIT",
                    "address": address,
                    "landmark": landmark,
                    "allowOutsideArea": allow_outside_area,
                    "fee": fee,
                    "healthCondition": health_condition,
                    "packagePurchaseId": purchase.id,
                },
            )
            created.append(session["id"])
    except ValueError as exc:
        for session_id in created:
            await db.session.update(where={"id": session_id}, data={"status": "CANCELLED"})
        if str(exc) == "CONFLICT":
            raise SlotUnavailable() from exc
        if str(exc) == PATIENT_CONFLICT:
            raise ValueError(PATIENT_CONFLICT_MESSAGE) from exc
        raise

    updated = await db.packagepurchase.update(
        where={"id": purchase.id},
        data={
            "therapistId": therapist_id,
            "startDate": datetime(start.year, start.month, start.day),
            "endDate": datetime(dates[-1].year, dates[-1].month, dates[-1].day),
            "weekdays": weekdays,
            "visitTime": time,
        },
        include=_INCLUDE,
    )
    return updated, created
