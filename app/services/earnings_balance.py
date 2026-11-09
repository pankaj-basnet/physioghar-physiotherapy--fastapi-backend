"""A therapist's withdrawable money, as pure functions of plain rows.

Nothing is stored: the balance is recomputed from completed sessions, their
payments and the therapist's payout requests every time it is asked for, so it
cannot drift from the money that actually moved. Nothing here touches the
database or reads the clock; the routes load the rows and pass `now`, so every
boundary (the exact end of the hold, Nepal midnight on the 1st) is
unit-tested directly.

What counts: a COMPLETED session whose payment was made online (not cash, a
real provider, not the manual rail) and has not been fully refunded. The
therapist earns the session fee: the platform fee is on top of it and a
discount is the platform's cost, so neither changes the share. A partial refund
takes the same fraction off the fee.

Known gap: a refund after money was withdrawn can push `total_earned` below
`withdrawn`. `available` clamps at zero; nothing claws the difference back.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from app.clock import to_nepal
from app.services.payments.registry import is_cash

CENT = Decimal("0.01")
CHART_MONTHS = 6

_EARNING_PAYMENT_STATUSES = ("COMPLETED", "REFUND_PENDING", "PARTIALLY_REFUNDED")
_IN_PROGRESS = ("REQUESTED", "APPROVED")
_ZERO = Decimal("0.00")


@dataclass(frozen=True)
class EarnedSession:
    session_id: str
    amount: Decimal
    ended_at: datetime  # Nepal wall-clock
    released: bool


@dataclass(frozen=True)
class MonthTotal:
    month: str  # "2026-06"
    amount: Decimal
    partial: bool


@dataclass(frozen=True)
class EarningsBalance:
    total_earned: Decimal
    on_hold: Decimal
    withdrawn: Decimal
    in_progress: Decimal
    available: Decimal
    monthly: list[MonthTotal]


def _money(value) -> Decimal:
    return Decimal(str(value))


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _pays_the_therapist(payment) -> bool:
    provider = str(payment.provider or "").strip().lower()
    return (
        payment.status in _EARNING_PAYMENT_STATUSES
        and not is_cash(payment.method)
        and provider not in ("", "manual")
    )


def _latest_online_payments(payments) -> dict[str, object]:
    """The payment that stands for each session: the latest-paid qualifying one."""
    chosen: dict[str, object] = {}
    for payment in payments:
        if not payment.sessionId or not _pays_the_therapist(payment):
            continue
        current = chosen.get(payment.sessionId)
        if current is None or _paid_at_key(payment) > _paid_at_key(current):
            chosen[payment.sessionId] = payment
    return chosen


def _paid_at_key(payment) -> datetime:
    return to_nepal(payment.paidAt) if payment.paidAt else datetime.min


def _share(session, payment) -> Decimal:
    """The therapist's part of one session: the fee less the refunded fraction."""
    fee = _quantize(_money(session.fee))
    paid = _money(payment.amount)
    refunded = _money(payment.amountRefunded or 0)
    if paid <= 0 or refunded <= 0:
        return fee
    kept = max(Decimal(0), paid - refunded)
    return _quantize(fee * kept / paid)


def _visit_end(session) -> datetime:
    """When the visit ended in Nepal time; its date for one never ended."""
    return to_nepal(session.endedAt) if session.endedAt else session.date


def earned_sessions(sessions, payments, now: datetime, hold_days: int) -> list[EarnedSession]:
    """Every completed session that earns the therapist money, in input order."""
    payment_of = _latest_online_payments(payments)
    release_line = to_nepal(now) - timedelta(days=hold_days)
    earned = []
    for session in sessions:
        payment = payment_of.get(session.id)
        if session.status != "COMPLETED" or payment is None:
            continue
        ended = _visit_end(session)
        earned.append(
            EarnedSession(
                session_id=session.id,
                amount=_share(session, payment),
                ended_at=ended,
                released=ended <= release_line,
            )
        )
    return earned


def _chart_months(now: datetime) -> list[str]:
    today = to_nepal(now)
    year, month = today.year, today.month
    months = []
    for _ in range(CHART_MONTHS):
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return months[::-1]


def monthly_series(earned: list[EarnedSession], now: datetime) -> list[MonthTotal]:
    """The last six Nepal-time months, oldest first; the current one is partial."""
    months = _chart_months(now)
    totals = {month: _ZERO for month in months}
    for item in earned:
        key = f"{item.ended_at.year:04d}-{item.ended_at.month:02d}"
        if key in totals:
            totals[key] += item.amount
    return [MonthTotal(m, totals[m], partial=(m == months[-1])) for m in months]


def compute_earnings(sessions, payments, requests, now: datetime, hold_days: int) -> EarningsBalance:
    """The whole picture: totals by state, what can be withdrawn, the chart.

    `totalEarned = withdrawn + inProgress + available` holds except where the
    clamp at zero applies (see the module note on refunds after a withdrawal).
    """
    earned = earned_sessions(sessions, payments, now, hold_days)
    total_earned = sum((e.amount for e in earned if e.released), _ZERO)
    on_hold = sum((e.amount for e in earned if not e.released), _ZERO)
    withdrawn = sum((_money(r.amount) for r in requests if r.status == "PAID"), _ZERO)
    in_progress = sum((_money(r.amount) for r in requests if r.status in _IN_PROGRESS), _ZERO)
    return EarningsBalance(
        total_earned=total_earned,
        on_hold=on_hold,
        withdrawn=withdrawn,
        in_progress=in_progress,
        available=max(_ZERO, total_earned - withdrawn - in_progress),
        monthly=monthly_series(earned, now),
    )
