import logging
from datetime import datetime, timedelta, timezone
from prisma import Prisma
from fastapi import HTTPException

from app.models.refund import PAYOUT_WALLETS

logger = logging.getLogger(__name__)


REASON_MAP = {
    "No-show": "NO_SHOW",
    "Double charge": "DOUBLE_CHARGE",
    "Service quality": "SERVICE_QUALITY",
    "Cancellation": "CANCELLATION",
    "Wrong amount": "WRONG_AMOUNT",
    "Other": "OTHER",
}

REASON_REVERSE = {v: k for k, v in REASON_MAP.items()}

STATUS_MAP = {
    "Pending": "PENDING",
    "Approved": "APPROVED",
    "Denied": "DENIED",
    # Execution states (payments/refunds.py): approval and the money going
    # back are separate steps.
    "Processing": "PROCESSING",
    "Completed": "COMPLETED",
    "Failed": "FAILED",
}

STATUS_REVERSE = {v: k for k, v in STATUS_MAP.items()}


#: Everything a case's row needs on the admin side.
_CASE_INCLUDE = {"patient": True, "payment": True, "transactions": True}


def _latest_transaction(r):
    transactions = getattr(r, "transactions", None)
    if not isinstance(transactions, list) or not transactions:
        return None
    return max(transactions, key=lambda t: t.createdAt)


def _payout_view(transaction) -> dict | None:
    if transaction is None:
        return None
    return {
        "id": transaction.id,
        "status": transaction.status,
        "claimedBy": transaction.claimedBy,
        "claimedAt": transaction.claimedAt.isoformat() if transaction.claimedAt else None,
        "paidVia": transaction.paidVia,
        "reference": transaction.providerRefundId,
        "paidAt": transaction.paidAt.date().isoformat() if transaction.paidAt else None,
        "proofUrl": transaction.proofUrl,
        "adminNote": transaction.adminNote,
        "failureReason": transaction.failureReason,
        "createdAt": transaction.createdAt.isoformat(),
    }


def next_action(r) -> str | None:
    """What this case is waiting for, or None when nothing is."""
    from app.services.payments.refunds import has_destination
    from app.services.payments.state import status_of

    if not getattr(r, "paymentId", None):
        return None
    state = status_of(r)
    if state == "PROCESSING":
        return "SEND_PAYOUT"
    if state == "APPROVED" and not has_destination(r):
        return "COLLECT_DETAILS"
    if state == "FAILED":
        return "RETRY" if has_destination(r) else "COLLECT_DETAILS"
    return None


def _build_refund_response(r) -> dict:
    payment_method = getattr(getattr(r, "payment", None), "method", None)
    return {
        "id": r.id,
        "patientId": r.patientId,
        "patient": r.patient.name if r.patient else "",
        "bookingId": r.bookingId,
        "amount": r.amount,
        "reason": REASON_REVERSE.get(r.reason, r.reason),
        "status": STATUS_REVERSE.get(r.status, r.status),
        "denyReason": r.denyReason,
        "resolvedAt": r.resolvedAt,
        "filed": r.createdAt.strftime("%Y-%m-%d") if r.createdAt else "",
        "assigneeId": getattr(r, "assigneeId", None),
        "source": getattr(r, "source", None),
        "complaintId": getattr(r, "complaintId", None),
        "notes": getattr(r, "notes", None),
        "paymentId": getattr(r, "paymentId", None),
        "patientNote": getattr(r, "patientNote", None),
        "evidenceUrl": getattr(r, "evidenceUrl", None),
        "expectedAmount": getattr(r, "expectedAmount", None),
        "refundMethod": getattr(r, "refundMethod", None),
        "refundWalletMobile": getattr(r, "refundWalletMobile", None),
        "refundBankName": getattr(r, "refundBankName", None),
        "refundAccountName": getattr(r, "refundAccountName", None),
        "refundAccountNumber": getattr(r, "refundAccountNumber", None),
        "paymentMethod": str(payment_method).upper() if isinstance(payment_method, str) else None,
        "nextAction": next_action(r),
        "payout": _payout_view(_latest_transaction(r)),
    }


def patient_case_view(r) -> dict:
    """A refund case as its patient sees it. Leaves out the admin's notes and
    the account details, which have no reason to travel back to the device."""
    from app.services.payments.state import status_of

    reason = str(getattr(r.reason, "value", r.reason) or "")
    state = status_of(r)
    latest = _latest_transaction(r)
    paid = latest if latest is not None and str(latest.status) == "COMPLETED" else None
    return {
        "id": r.id,
        "bookingId": r.bookingId,
        "paymentId": getattr(r, "paymentId", None),
        "amount": float(r.amount or 0),
        "reason": REASON_REVERSE.get(reason, reason),
        "status": STATUS_REVERSE.get(state, state),
        "denyReason": r.denyReason,
        "filed": r.createdAt,
        "resolvedAt": r.resolvedAt,
        "refundMethod": getattr(r, "refundMethod", None),
        "needsPayoutDetails": next_action(r) == "COLLECT_DETAILS",
        "paidVia": getattr(paid, "paidVia", None),
        "paymentReference": getattr(paid, "providerRefundId", None),
        "paidOn": paid.paidAt.date().isoformat() if paid and paid.paidAt else None,
    }


#: A case still in play. A denied or completed one does not block a new claim.
OPEN_CASE_STATUSES = ["PENDING", "APPROVED", "PROCESSING", "FAILED"]
CLAIMABLE_PAYMENT_STATUSES = ("COMPLETED", "PARTIALLY_REFUNDED")
EVIDENCE_URL_PREFIX = "/api/v1/uploads/evidence/"


def payout_destination(data: dict) -> dict:
    """The patient's wallet, as the case stores it. An admin sends the money
    by hand, so the number and the name on it are always needed."""
    method = data.get("refundMethod")
    mobile = (data.get("walletMobile") or "").strip()
    holder = (data.get("accountHolder") or "").strip()
    if method not in PAYOUT_WALLETS:
        raise HTTPException(400, "Choose eSewa, Khalti or Fonepay.")
    if not mobile or not holder:
        raise HTTPException(400, "A mobile number and the account holder's name are required.")
    return {
        "refundMethod": method,
        "refundWalletMobile": mobile,
        "refundAccountName": holder,
        "refundBankName": None,
        "refundAccountNumber": None,
    }


async def _claim_deadlines(db: Prisma, payments: list, window_days: int) -> dict:
    """The last day to claim, per payment id."""
    from app.services.refund_policy import claim_deadline

    session_ids = list({p.sessionId for p in payments if getattr(p, "sessionId", None)})
    sessions = (
        await db.session.find_many(where={"id": {"in": session_ids}}) if session_ids else []
    )
    by_id = {s.id: s for s in sessions or []}
    return {
        p.id: claim_deadline(p, by_id.get(getattr(p, "sessionId", None)), window_days)
        for p in payments
    }


async def claim_windows(db: Prisma, payments: list) -> dict:
    """Per payment, its claim deadline and whether a claim can be made now.
    Only informs the screens, so a lookup failure must not break the list."""
    from app.services.payments.state import status_of
    from app.services.refund_policy import get_refund_policy, window_is_open

    if not payments:
        return {}
    try:
        policy = await get_refund_policy(db)
        deadlines = await _claim_deadlines(db, payments, policy["claimWindowDays"])
        open_cases = await db.refund.find_many(
            where={
                "paymentId": {"in": [p.id for p in payments]},
                "status": {"in": OPEN_CASE_STATUSES},
            }
        )
    except Exception:
        logger.exception("Could not work out refund claim windows")
        return {}
    busy = {r.paymentId for r in open_cases or []}
    result = {}
    for payment in payments:
        deadline = deadlines[payment.id]
        remaining = float(payment.amount or 0) - float(getattr(payment, "amountRefunded", 0) or 0)
        result[payment.id] = {
            "refundDeadline": deadline,
            "canClaimRefund": (
                status_of(payment) in CLAIMABLE_PAYMENT_STATUSES
                and remaining > 0
                and payment.id not in busy
                and window_is_open(deadline)
            ),
        }
    return result


async def set_payout_details(
    db: Prisma, refund_id: str, data: dict, *, patient_id: str | None = None
):
    """Record where a refund goes. A patient only fills in what is missing on
    their own case; an admin can also correct a case that is not being paid."""
    from app.services.payments.refunds import has_destination
    from app.services.payments.state import status_of

    refund = await db.refund.find_unique(where={"id": refund_id})
    if not refund or (patient_id is not None and refund.patientId != patient_id):
        raise HTTPException(404, "Refund not found")
    if not getattr(refund, "paymentId", None) or status_of(refund) not in ("APPROVED", "FAILED"):
        raise HTTPException(409, "This refund is not waiting for payout details.")
    if patient_id is not None and has_destination(refund):
        raise HTTPException(409, "We already have the payout details for this refund.")
    return await db.refund.update(where={"id": refund_id}, data=payout_destination(data))


async def file_patient_claim(db: Prisma, patient_id: str, data: dict):
    """Open a refund case from a patient's claim. It only asks: an admin still
    decides, as for every other case."""
    from app.services.payments.money import quantize, to_decimal
    from app.services.payments.refunds import refundable_amount
    from app.services.payments.state import status_of
    from app.services.refund_policy import claim_deadline, get_refund_policy, window_is_open

    payment = await db.payment.find_unique(where={"id": data["paymentId"]})
    if not payment or payment.userId != patient_id:
        raise HTTPException(404, "Payment not found")
    if status_of(payment) not in CLAIMABLE_PAYMENT_STATUSES:
        raise HTTPException(409, "This payment cannot be refunded.")

    policy = await get_refund_policy(db)
    session = (
        await db.session.find_unique(where={"id": payment.sessionId})
        if getattr(payment, "sessionId", None)
        else None
    )
    deadline = claim_deadline(payment, session, policy["claimWindowDays"])
    if not window_is_open(deadline):
        raise HTTPException(
            409, f"The refund window for this payment ended on {deadline:%d %b %Y}."
        )

    existing = await db.refund.find_first(
        where={"paymentId": payment.id, "status": {"in": OPEN_CASE_STATUSES}}
    )
    if existing:
        raise HTTPException(409, "A refund request for this payment is already open.")

    note = (data.get("note") or "").strip() or None
    reason = data["reason"]
    if reason == "OTHER" and not note:
        raise HTTPException(400, "Please tell us what happened.")

    evidence_url = data.get("evidenceUrl")
    if evidence_url and not evidence_url.startswith(EVIDENCE_URL_PREFIX):
        raise HTTPException(400, "That screenshot could not be attached. Please add it again.")

    available = await refundable_amount(db, payment)
    if available <= 0:
        raise HTTPException(409, "This payment has already been refunded.")

    amount = available
    expected = None
    if reason == "WRONG_AMOUNT":
        if data.get("expectedAmount") is None:
            raise HTTPException(400, "Please enter the amount you should have paid.")
        expected = quantize(to_decimal(data["expectedAmount"]))
        amount = quantize(to_decimal(payment.amount) - expected)
        if amount <= 0:
            raise HTTPException(400, "That is not less than the amount you paid.")
        if amount > available:
            raise HTTPException(400, f"Only {available} can still be refunded on this payment.")

    return await db.refund.create(
        data={
            "patientId": patient_id,
            "bookingId": payment.sessionId or payment.id,
            "paymentId": payment.id,
            "amount": amount,
            "reason": reason,
            "status": "PENDING",
            "source": "PATIENT_SUBMITTED",
            "patientNote": note,
            "evidenceUrl": evidence_url,
            "expectedAmount": expected,
            **payout_destination(data),
        }
    )


async def get_refunds(
    db: Prisma,
    skip: int = 0,
    limit: int = 10,
    search: str | None = None,
    reason: str | None = None,
    status: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    sort_by: str | None = None,
    sort_order: str = "desc",
):
    where: dict = {}
    if reason:
        where["reason"] = REASON_MAP.get(reason, reason)
    if status:
        where["status"] = STATUS_MAP.get(status, status)
    if date_from:
        try:
            where["createdAt"] = {"gte": datetime.fromisoformat(date_from)}
        except (ValueError, TypeError):
            pass
    if date_to:
        try:
            dt_to = datetime.fromisoformat(date_to)
            if "createdAt" in where:
                where["createdAt"]["lte"] = dt_to
            else:
                where["createdAt"] = {"lte": dt_to}
        except (ValueError, TypeError):
            pass
    if search and search.lower().startswith("bk-"):
        where["bookingId"] = {"endsWith": search[3:].lower(), "mode": "insensitive"}
    elif search:
        where["OR"] = [
            {"patient": {"name": {"contains": search, "mode": "insensitive"}}},
            {"bookingId": {"contains": search, "mode": "insensitive"}},
        ]

    order: dict = {}
    if sort_by and sort_by in ("amount", "reason", "status", "filed", "createdAt", "patient"):
        if sort_by == "patient":
            order["patient"] = {"name": sort_order}
        elif sort_by == "filed":
            order["createdAt"] = sort_order
        else:
            order[sort_by] = sort_order
    else:
        order["createdAt"] = "desc"

    items = await db.refund.find_many(
        where=where,
        order=order,
        skip=skip,
        take=limit,
        include=_CASE_INCLUDE,
    )
    total = await db.refund.count(where=where)
    rows = [_build_refund_response(r) for r in items]
    await _flag_outside_window(db, items, rows)
    return rows, total


async def _flag_outside_window(db: Prisma, cases: list, rows: list[dict]) -> None:
    """Admins can open a case after patients no longer could. Worth a warning
    before they approve it, never a reason to fail the list."""
    from app.services.payments.state import status_of
    from app.services.refund_policy import get_refund_policy, window_is_open

    payments = [
        r.payment
        for r in cases
        if str(getattr(r, "source", "")) == "ADMIN_MANUAL"
        and status_of(r) == "PENDING"
        and getattr(r, "payment", None) is not None
    ]
    if not payments:
        return
    try:
        policy = await get_refund_policy(db)
        deadlines = await _claim_deadlines(db, payments, policy["claimWindowDays"])
    except Exception:
        logger.exception("Could not check the claim window for admin refund cases")
        return
    for case, row in zip(cases, rows):
        deadline = deadlines.get(getattr(case, "paymentId", None))
        if deadline is not None and str(getattr(case, "source", "")) == "ADMIN_MANUAL":
            row["outsideClaimWindow"] = not window_is_open(deadline)


async def link_payment(db: Prisma, patient_id: str, booking_id: str, payment_id: str | None):
    """The payment a refund case is for. An explicit id must belong to the
    patient; otherwise the booking's single settled payment is used. Returns
    the payment or None (a case can still be filed unlinked and resolved by
    hand)."""
    if payment_id:
        payment = await db.payment.find_unique(where={"id": payment_id})
        if not payment or payment.userId != patient_id:
            raise HTTPException(404, "Payment not found for this patient")
        return payment
    settled = await db.payment.find_many(
        where={
            "sessionId": booking_id,
            "userId": patient_id,
            "status": {"in": ["COMPLETED", "PARTIALLY_REFUNDED"]},
        }
    )
    if isinstance(settled, list) and len(settled) == 1:
        return settled[0]
    return None


async def check_refund_amount(db: Prisma, payment, amount) -> None:
    """A refund can never ask for more than is still refundable."""
    from app.services.payments.money import quantize
    from app.services.payments.refunds import refundable_amount

    available = await refundable_amount(db, payment)
    if quantize(amount) > available:
        raise HTTPException(
            400, f"Refund of {quantize(amount)} exceeds the refundable {available} on this payment"
        )


async def create_refund(db: Prisma, data: dict):
    from app.services.payments.money import quantize

    payment = await link_payment(
        db, data["patientId"], data["bookingId"], data.pop("paymentId", None)
    )
    if payment is not None:
        await check_refund_amount(db, payment, data["amount"])
        data["paymentId"] = payment.id
    data["amount"] = quantize(data["amount"])
    data["reason"] = REASON_MAP.get(data["reason"], data["reason"])
    if "status" in data and data["status"]:
        data["status"] = STATUS_MAP.get(data["status"], data["status"])
    else:
        data["status"] = "PENDING"

    refund = await db.refund.create(
        data=data,
        include={"patient": True},
    )
    return _build_refund_response(refund)


async def get_refund(db: Prisma, refund_id: str):
    r = await db.refund.find_unique(
        where={"id": refund_id},
        include={**_CASE_INCLUDE, "complaint": True},
    )
    if not r:
        return None
    resp = _build_refund_response(r)
    if r.complaint:
        resp["complaintId"] = r.complaint.id
    return resp


async def update_refund(db: Prisma, refund_id: str, data: dict):
    if data.get("amount") is not None:
        from app.services.payments.money import quantize
        from app.services.payments.state import status_of

        existing = await db.refund.find_unique(where={"id": refund_id})
        if existing and status_of(existing) not in ("PENDING", "FAILED"):
            raise HTTPException(409, "The amount of a refund in progress or decided cannot change")
        if existing and getattr(existing, "paymentId", None):
            payment = await db.payment.find_unique(where={"id": existing.paymentId})
            if payment:
                await check_refund_amount(db, payment, data["amount"])
        data["amount"] = quantize(data["amount"])
    if "reason" in data and data["reason"]:
        data["reason"] = REASON_MAP.get(data["reason"], data["reason"])
    if "status" in data and data["status"]:
        data["status"] = STATUS_MAP.get(data["status"], data["status"])
        if data["status"] in ("APPROVED", "DENIED") and "resolvedAt" not in data:
            data["resolvedAt"] = datetime.now(timezone.utc)

    updated = await db.refund.update(
        where={"id": refund_id},
        data=data,
        include=_CASE_INCLUDE,
    )
    return _build_refund_response(updated)


async def delete_refund(db: Prisma, refund_id: str):
    await db.refund.delete(where={"id": refund_id})


async def assign_refund(db: Prisma, refund_id: str, assignee_id: str):
    updated = await db.refund.update(
        where={"id": refund_id},
        data={"assigneeId": assignee_id},
        include={"patient": True},
    )
    return _build_refund_response(updated)


async def create_manual_case(db: Prisma, payload: dict, admin_id: str):
    if payload.get("alsoCreateDispute"):
        desc = payload.get("disputeDescription", "")
        if not desc or len(desc) < 20:
            raise HTTPException(422, "disputeDescription must be at least 20 characters")
        if not payload.get("disputeCategory"):
            raise HTTPException(422, "disputeCategory is required when alsoCreateDispute is true")

    from app.services.payments.money import quantize

    payment = await link_payment(
        db, payload["patientId"], payload["bookingId"], payload.get("paymentId")
    )
    if payment is not None:
        await check_refund_amount(db, payment, payload["amount"])

    complaint = None
    refund = None

    async with db.tx() as tx:
        if payload.get("alsoCreateDispute"):
            complaint = await tx.complaint.create(
                data={
                    "type": "billing_dispute",
                    "complainantId": payload["patientId"],
                    "complainantName": await _resolve_name(tx, payload["patientId"]),
                    "againstId": "N/A",
                    "againstName": "N/A",
                    "category": payload["disputeCategory"],
                    "priority": payload.get("disputePriority", "Normal"),
                    "status": "Open",
                    "description": payload["disputeDescription"],
                    "bookingId": payload["bookingId"],
                    "preferredOutcome": "Refund",
                    "assignee": payload.get("assigneeId"),
                    "source": "ADMIN_MANUAL",
                    "adminNotes": payload.get("notes"),
                }
            )

        refund = await tx.refund.create(
            data={
                "patientId": payload["patientId"],
                "bookingId": payload["bookingId"],
                "paymentId": payment.id if payment is not None else None,
                "amount": quantize(payload["amount"]),
                "reason": REASON_MAP.get(payload["reason"], payload["reason"]),
                "status": "PENDING",
                "assigneeId": payload.get("assigneeId"),
                "source": "ADMIN_MANUAL",
                "notes": payload.get("notes"),
                "complaintId": complaint.id if complaint else None,
            },
            include={"patient": True},
        )

        if complaint:
            await tx.complaint.update(
                where={"id": complaint.id}, data={"refundId": refund.id}
            )

    from app.services.activity_log import log_admin_activity
    await log_admin_activity(
        db=db,
        admin_id=admin_id,
        action="CREATE_MANUAL_REFUND_CASE",
        target_type="Refund",
        target_id=refund.id,
        metadata={
            "linkedComplaintId": complaint.id if complaint else None,
            "source": "ADMIN_MANUAL",
            "amount": float(payload["amount"]),
        },
    )

    refund_resp = _build_refund_response(refund)
    complaint_resp = None
    if complaint:
        complaint_resp = {
            "id": complaint.id,
            "type": complaint.type,
            "status": complaint.status,
            "category": complaint.category,
        }

    return {"refund": refund_resp, "complaint": complaint_resp}


async def _resolve_name(db: Prisma, user_id: str) -> str:
    user = await db.user.find_unique(where={"id": user_id})
    return user.name if user else "Unknown"


async def get_refund_stats(db: Prisma):
    from app import settings
    from app.clock import nepal_midnight_utc, nepal_today

    pending = await db.refund.count(where={"status": "PENDING"})
    awaiting_payout = await db.refund.count(where={"status": "PROCESSING"})
    overdue = await db.refundtransaction.count(
        where={
            "status": "PROCESSING",
            "createdAt": {
                "lt": datetime.now(timezone.utc)
                - timedelta(hours=settings.refund_overdue_after_hours)
            },
        }
    )

    # Money that actually went back this month, by the day it was resolved.
    month_start = nepal_midnight_utc(nepal_today().replace(day=1))
    completed = await db.refund.find_many(
        where={"status": "COMPLETED", "resolvedAt": {"gte": month_start}}
    )
    refunded_this_month = sum(float(r.amount or 0) for r in completed or [])

    total_refunds = await db.refund.count()
    denied = await db.refund.count(where={"status": "DENIED"})
    dispute_rate = round((denied / total_refunds * 100) if total_refunds > 0 else 0.0, 1)

    resolved = await db.refund.find_many(
        where={"status": {"in": ["APPROVED", "DENIED", "COMPLETED"]}, "resolvedAt": {"not": None}},
        include={"patient": True},
    )
    if resolved:
        total_days = sum(
            (r.resolvedAt - r.createdAt).days for r in resolved if r.resolvedAt
        )
        avg_days = round(total_days / len(resolved), 1)
    else:
        avg_days = 0.0

    return {
        "pending": pending,
        "refundedThisMonth": refunded_this_month,
        "disputeRate": dispute_rate,
        "avgResolutionDays": avg_days,
        "awaitingPayout": awaiting_payout,
        "overdue": overdue,
    }
