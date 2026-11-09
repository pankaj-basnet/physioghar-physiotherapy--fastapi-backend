"""A therapist's earnings picture, loaded from the database.

The rules live in `earnings_balance.py`; this module only fetches the rows they
need: the completed sessions, the payments that paid for them, and the payout
requests. It runs on either the plain client or a transaction handle, which is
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

_PAYING_STATUSES = ["COMPLETED", "REFUND_PENDING", "PARTIALLY_REFUNDED"]


async def load_earnings(
    db: Prisma, therapist_id: str, now: datetime | None = None
) -> tuple[EarningsBalance, list]:
    """The balance now, and every payout request of the therapist (newest first)."""
    now = now or datetime.now(UTC)
    sessions = await db.session.find_many(
        where={"therapistId": therapist_id, "status": "COMPLETED"}
    )
    payments = (
        await db.payment.find_many(
            where={
                "sessionId": {"in": [s.id for s in sessions]},
                "status": {"in": _PAYING_STATUSES},
            }
        )
        if sessions
        else []
    )
    requests = await db.payoutrequest.find_many(
        where={"therapistId": therapist_id}, order={"requestedAt": "desc"}
    )
    balance = compute_earnings(sessions, payments, requests, now, settings.payout_hold_days)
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
