"""The payment state machine.

Payment.status is changed here and nowhere else. Every change is a
compare-and-set on the status the caller read (`update_many` filtered on the
old status), so two callbacks racing for the same payment cannot both "win":
exactly one transition happens and only its caller runs the follow-up
(promoting the booking, notifying, counting revenue).

    PENDING ──▶ COMPLETED ──▶ REFUND_PENDING ──▶ PARTIALLY_REFUNDED ──▶ REFUNDED
       │            ▲  ▲            │   ▲                │
       ├▶ FAILED ───┘  │            │   └────────────────┘
       └▶ CANCELLED ───┘            └──▶ COMPLETED   (refund failed / denied)

FAILED/CANCELLED ──▶ COMPLETED is a *late settlement*: the provider says the
money moved after we gave up on it. Only a provider-verified source (or an
admin who checked the merchant panel) may make it.
"""

import logging
from datetime import datetime, timezone

from prisma import Prisma

from .gateway import (
    CANCELLED,
    COMPLETED,
    FAILED,
    PARTIALLY_REFUNDED,
    PENDING,
    REFUND_PENDING,
    REFUNDED,
)

logger = logging.getLogger(__name__)

ALL_STATUSES = (
    PENDING,
    COMPLETED,
    FAILED,
    CANCELLED,
    REFUND_PENDING,
    PARTIALLY_REFUNDED,
    REFUNDED,
)

# Sources whose word on a payment comes from the provider itself.
PROVIDER_SOURCES = {"callback", "confirm", "webhook", "reconcile"}

_ALLOWED: dict[str, set[str]] = {
    PENDING: {COMPLETED, FAILED, CANCELLED},
    FAILED: {COMPLETED},
    CANCELLED: {COMPLETED},
    COMPLETED: {REFUND_PENDING, REFUNDED},
    REFUND_PENDING: {COMPLETED, PARTIALLY_REFUNDED, REFUNDED},
    PARTIALLY_REFUNDED: {REFUND_PENDING, REFUNDED},
    REFUNDED: set(),
}

# Edges only a provider-verified source or an admin may take.
_RESTRICTED: dict[tuple[str, str], set[str]] = {
    (FAILED, COMPLETED): PROVIDER_SOURCES | {"admin"},
    (CANCELLED, COMPLETED): PROVIDER_SOURCES | {"admin"},
    # Straight to REFUNDED without the refund flow: an admin recording a refund
    # made outside the system (eSewa merchant panel, cash handed back).
    (COMPLETED, REFUNDED): {"admin"},
    (REFUND_PENDING, COMPLETED): {"refund", "admin"},
    (REFUND_PENDING, PARTIALLY_REFUNDED): {"refund"},
    (REFUND_PENDING, REFUNDED): {"refund", "admin"},
    (COMPLETED, REFUND_PENDING): {"refund"},
    (PARTIALLY_REFUNDED, REFUND_PENDING): {"refund"},
    (PARTIALLY_REFUNDED, REFUNDED): {"admin"},
}

# Statuses that represent captured money; a payment in one of these may not be
# deleted, cancelled or overwritten by hand.
CAPTURED_STATUSES = {COMPLETED, REFUND_PENDING, PARTIALLY_REFUNDED, REFUNDED}


class InvalidTransition(Exception):
    def __init__(self, from_status: str, to_status: str, source: str):
        self.from_status = from_status
        self.to_status = to_status
        self.source = source
        super().__init__(
            f"Payment cannot move from {from_status} to {to_status} ({source})"
        )


def status_of(payment) -> str:
    raw = getattr(payment, "status", "") or ""
    return str(getattr(raw, "value", raw)).upper()


def can_transition(from_status: str, to_status: str, source: str) -> bool:
    if to_status not in _ALLOWED.get(from_status, set()):
        return False
    allowed_sources = _RESTRICTED.get((from_status, to_status))
    return allowed_sources is None or source in allowed_sources


async def record_audit(
    db: Prisma,
    payment_id: str,
    from_status: str,
    to_status: str,
    *,
    source: str,
    actor_id: str | None = None,
    detail: str | None = None,
) -> None:
    """Never raises: the audit row must not undo the change it describes."""
    try:
        await db.paymentauditlog.create(
            data={
                "paymentId": payment_id,
                "fromStatus": from_status,
                "toStatus": to_status,
                "source": source,
                "actorId": actor_id,
                "detail": (detail or "")[:500] or None,
            }
        )
    except Exception:
        logger.exception("Could not write payment audit row for %s", payment_id)


async def transition_payment(
    db: Prisma,
    payment,
    to_status: str,
    *,
    source: str,
    actor_id: str | None = None,
    detail: str | None = None,
    data: dict | None = None,
):
    """Move `payment` to `to_status`. Returns `(payment, changed)`.

    `changed` is False when the payment is already there, or when another
    writer moved it first (the compare-and-set matched nothing); the returned
    payment is then the current row, and the caller must not run follow-ups.
    Raises InvalidTransition for an edge the state machine does not allow.
    """
    from_status = status_of(payment)
    to_status = to_status.upper()
    if from_status == to_status:
        return payment, False
    if not can_transition(from_status, to_status, source):
        raise InvalidTransition(from_status, to_status, source)

    fields = {"status": to_status, **(data or {})}
    if to_status == COMPLETED and from_status in (PENDING, FAILED, CANCELLED):
        fields.setdefault("paidAt", datetime.now(timezone.utc))

    changed = await db.payment.update_many(
        where={"id": payment.id, "status": from_status}, data=fields
    )
    current = await db.payment.find_unique(where={"id": payment.id})
    if not changed:
        logger.info(
            "Payment %s left %s before %s could move it to %s",
            payment.id, from_status, source, to_status,
        )
        return current or payment, False

    logger.info(
        "Payment %s %s -> %s (%s)", payment.id, from_status, to_status, source
    )
    await record_audit(
        db, payment.id, from_status, to_status,
        source=source, actor_id=actor_id, detail=detail,
    )
    return current or payment, True
