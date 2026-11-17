"""A therapist's earnings picture, loaded from the database.

The rules live in `earnings_balance.py`; this module only fetches the rows they
need: the completed sessions, the payments that paid for them, the active
bonuses, and the payout requests. It runs on either the plain client or a transaction handle, which is
how a new request recomputes the balance under the therapist's lock.
"""

from datetime import UTC, datetime
from decimal import Decimal

from fastapi import HTTPException, status
from prisma import Prisma

from app.config import settings
from app.services.earnings_balance import EarningsBalance, compute_earnings
from app.services.notification import log_admin_notification
from app.services.payout_accounts import account_label, lock_therapist_payouts

# REFUNDED is loaded too, so a fully refunded cash/manual visit is not counted as cash earned.
_PAYING_STATUSES = ["COMPLETED", "REFUND_PENDING", "PARTIALLY_REFUNDED", "REFUNDED"]


async def _paying_payments(db: Prisma, sessions) -> list:
    """Payments that paid for these visits: one per visit, or one per package."""
    lookups = [{"sessionId": {"in": [s.id for s in sessions]}}]
    packages = sorted({s.packagePurchaseId for s in sessions if getattr(s, "packagePurchaseId", None)})
    if packages:
        lookups.append({"packagePurchaseId": {"in": packages}})
    return await db.payment.find_many(
        where={"OR": lookups, "status": {"in": _PAYING_STATUSES}}
    )


async def load_earnings(
    db: Prisma, therapist_id: str, now: datetime | None = None
) -> tuple[EarningsBalance, list]:
    """The balance now, and every payout request of the therapist (newest first)."""
    now = now or datetime.now(UTC)
    sessions = await db.session.find_many(
        where={"therapistId": therapist_id, "status": "COMPLETED"}
    )
    payments = await _paying_payments(db, sessions) if sessions else []
    requests = await db.payoutrequest.find_many(
        where={"therapistId": therapist_id},
        order=[{"requestedAt": "desc"}, {"id": "desc"}],
    )
    bonuses = await db.therapistbonus.find_many(
        where={"therapistId": therapist_id, "status": "ACTIVE"}
    )
    balance = compute_earnings(
        sessions, payments, requests, now, settings.payout_hold_days, bonuses
    )
    return balance, requests


def rupees(amount) -> str:
    """`Rs 10,000`, or `Rs 1,500.25` when there are paise."""
    value = Decimal(str(amount))
    return f"Rs {value:,.2f}" if value % 1 else f"Rs {value:,.0f}"


def _reference(number: int) -> str:
    return f"PO-{number:04d}"


def _same_request(existing, amount: Decimal, account_id: str) -> bool:
    return Decimal(str(existing.amount)) == amount and existing.accountId == account_id


async def _next_reference(tx: Prisma) -> str:
    rows = await tx.query_raw("SELECT nextval('payout_reference_seq') AS n")
    return _reference(int(rows[0]["n"]))


async def create_request(
    db: Prisma,
    therapist,
    *,
    amount: Decimal,
    account_id: str,
    idempotency_key: str,
):
    """Open a payout request; returns it and whether it is new.

    The whole decision runs under the therapist's lock inside one transaction:
    the balance is recomputed after the lock is taken, so two simultaneous
    requests are checked one after the other and cannot together overdraw. A key
    that was already used answers with the request it made (`False`); the same
    key with a different amount or account is a 409.
    """
    if amount < settings.payout_min_npr:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"The minimum payout is {rupees(settings.payout_min_npr)}",
        )
    if amount > settings.payout_max_npr:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"The maximum payout per request is {rupees(settings.payout_max_npr)}",
        )

    async with db.tx() as tx:
        await lock_therapist_payouts(tx, therapist.id)

        existing = await tx.payoutrequest.find_first(
            where={"therapistId": therapist.id, "idempotencyKey": idempotency_key}
        )
        if existing:
            if _same_request(existing, amount, account_id):
                return existing, False
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                "This request key was already used for a different payout",
            )

        account = await tx.payoutaccount.find_first(
            where={"id": account_id, "therapistId": therapist.id, "deletedAt": None}
        )
        if not account:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Payout account not found")

        balance, _ = await load_earnings(tx, therapist.id)
        if amount > balance.available:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Insufficient balance")

        request = await tx.payoutrequest.create(
            data={
                "reference": await _next_reference(tx),
                "therapistId": therapist.id,
                "accountId": account.id,
                "accountType": account.type,
                "accountLabel": account_label(account.type, account.bankName),
                "accountNumber": account.number,
                "accountBankName": account.bankName,
                "amount": amount,
                "idempotencyKey": idempotency_key,
            }
        )

    await log_admin_notification(
        db,
        category="payout",
        message=(
            f"Payout request {request.reference}: {therapist.name} asked for "
            f"{rupees(amount)}"
        ),
        action_type="payout",
        action_id=request.id,
    )
    return request, True


def payout_timeline(request) -> list[dict]:
    """The steps of one payout for the detail screen: what happened, what is next.

    A rejected request shows only the steps it went through, ending in the
    rejection; the others always show all four, from `REQUESTED` to `PAID`.
    """
    steps = [{"step": "REQUESTED", "at": request.requestedAt, "state": "done"}]
    if request.status == "REJECTED":
        if request.approvedAt:
            steps.append({"step": "APPROVED", "at": request.approvedAt, "state": "done"})
        steps.append({"step": "REJECTED", "at": request.rejectedAt, "state": "done"})
        return steps

    approved = request.status in ("APPROVED", "PAID")
    steps.append(
        {
            "step": "APPROVED",
            "at": request.approvedAt if approved else None,
            "state": "done" if approved else "waiting",
        }
    )
    sending = {"REQUESTED": "waiting", "APPROVED": "current", "PAID": "done"}[request.status]
    steps.append({"step": "SENDING", "at": None, "state": sending})
    paid = request.status == "PAID"
    steps.append(
        {
            "step": "PAID",
            "at": request.paidAt if paid else None,
            "state": "done" if paid else "waiting",
        }
    )
    return steps


_FILTERS = {
    "ALL": None,
    "IN_PROGRESS": ("REQUESTED", "APPROVED"),
    "PAID": ("PAID",),
    "REJECTED": ("REJECTED",),
}


def payout_counts(requests) -> dict[str, int]:
    def count(*statuses):
        return sum(1 for r in requests if r.status in statuses)

    return {
        "all": len(requests),
        "inProgress": count("REQUESTED", "APPROVED"),
        "paid": count("PAID"),
        "rejected": count("REJECTED"),
    }


def page_payouts(requests, status_filter: str, limit: int, cursor: str | None):
    """One page of the (newest first) requests that match `status_filter`.

    The cursor is the id of the last row of the previous page. Returns the page
    and the next cursor (None on the last page); ValueError for a cursor that is
    not in the filtered list.
    """
    wanted = _FILTERS[status_filter]
    matching = [r for r in requests if wanted is None or r.status in wanted]
    start = 0
    if cursor:
        ids = [r.id for r in matching]
        if cursor not in ids:
            raise ValueError("Invalid cursor")
        start = ids.index(cursor) + 1
    page = matching[start : start + limit]
    more = start + limit < len(matching)
    return page, (page[-1].id if page and more else None)
