"""A therapist's earnings picture, loaded from the database.

The rules live in `earnings_balance.py`; this module only fetches the rows they
need: the completed sessions, the payments that paid for them, and the payout
requests. It runs on either the plain client or a transaction handle, which is
how a new request recomputes the balance under the therapist's lock.
"""

from datetime import UTC, datetime

from prisma import Prisma

from app.config import settings
from app.services.earnings_balance import EarningsBalance, compute_earnings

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
