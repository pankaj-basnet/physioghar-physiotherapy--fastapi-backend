"""What a payment is still worth once refunds are taken off it."""

from decimal import Decimal

from .gateway import COMPLETED, PARTIALLY_REFUNDED, REFUND_PENDING, REFUNDED

#: Payments whose money the platform still holds, in full or in part.
HELD_STATUSES = [COMPLETED, REFUND_PENDING, PARTIALLY_REFUNDED]


def _number(value) -> float:
    return float(value) if isinstance(value, (int, float, Decimal)) else 0.0


def net_amount(payment) -> float:
    """What was received less what has gone back."""
    return _number(payment.amount) - _number(getattr(payment, "amountRefunded", 0))


def _status(payment) -> str:
    raw = getattr(payment, "status", "") or ""
    return str(getattr(raw, "value", raw))


def fully_refunded_sessions(payments) -> set:
    """Visits whose money all went back. Refunding a duplicate charge leaves
    the real payment in place, so that visit is still earned."""
    refunded = {p.sessionId for p in payments if _status(p) == REFUNDED}
    still_held = {p.sessionId for p in payments if _status(p) in HELD_STATUSES}
    return refunded - still_held
