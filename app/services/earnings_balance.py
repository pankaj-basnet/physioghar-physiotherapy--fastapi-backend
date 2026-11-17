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

A package is paid once, up front, by one payment that belongs to the purchase
and to no single visit. Each completed visit of an online-paid package earns its
own fee. Cancelling a package refunds only the visits not yet done, so that
refund never reduces a completed visit's share.

A completed visit is *released* (counts toward `total_earned`, can be withdrawn)
when the patient confirmed it, or when the hold has elapsed and the patient did
not dispute it (SCRUM-130). A confirmation releases it at once, before the hold
ends, and beats a dispute an admin later overrode. A disputed visit that was
never confirmed stays on hold however long it waits, until an admin resolves
it. A visit with neither answer (every one completed before that feature
shipped) is released after the hold exactly as it always was.

Bonuses (`TherapistBonus`, e.g. points redeemed into earnings) are added on top: an ACTIVE
bonus is on hold until its `releaseAt`, then counts toward `total_earned`. A
REVERSED one never counts (the loader does not even fetch it).

Cash (and manual) visits: a COMPLETED session with no qualifying online
payment is money the therapist already collected in hand. It counts as
`cash_earned` (its fee, no hold) and shows in the monthly chart, but it is never
part of `total_earned`, so it can never be withdrawn. A visit whose payment was
fully refunded is left out.

Known gap: a refund after money was withdrawn can push `total_earned` below
`withdrawn`. `available` clamps at zero; nothing claws the difference back.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from app.clock import to_nepal
from app.services.payments.registry import is_cash
from app.services.payments.revenue import fully_refunded_sessions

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
    # Nepal wall-clock moment the money became (or becomes) available: the
    # patient's confirmation when that came first, else the end of the hold.
    # None while it is on hold with no way out but an admin (a dispute).
    released_at: datetime | None = None


@dataclass(frozen=True)
class MonthTotal:
    month: str  # "2026-06"
    amount: Decimal  # sessions + bonuses
    partial: bool
    bonus: Decimal = Decimal("0.00")  # the bonus part of `amount`
    cash: Decimal = Decimal("0.00")  # the cash-collected part of `amount`


@dataclass(frozen=True)
class EarningsBalance:
    total_earned: Decimal
    on_hold: Decimal
    withdrawn: Decimal
    in_progress: Decimal
    available: Decimal
    monthly: list[MonthTotal]
    # The bonus parts of total_earned and on_hold.
    bonus_earned: Decimal = Decimal("0.00")
    bonus_on_hold: Decimal = Decimal("0.00")
    # Fees of completed visits paid in cash/manually. Not withdrawable, not in total_earned.
    cash_earned: Decimal = Decimal("0.00")


@dataclass(frozen=True)
class CashSession:
    session_id: str
    amount: Decimal
    ended_at: datetime  # Nepal wall-clock


def _money(value) -> Decimal:
    return Decimal(str(value))


def _quantize(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def pays_the_therapist(payment) -> bool:
    """An online payment that earns the therapist money (not cash or manual)."""
    provider = str(payment.provider or "").strip().lower()
    return (
        payment.status in _EARNING_PAYMENT_STATUSES
        and not is_cash(payment.method)
        and provider not in ("", "manual")
    )


def _latest_online_payments(payments, key) -> dict[str, object]:
    """The qualifying payment per `key(payment)`: the latest-paid one."""
    chosen: dict[str, object] = {}
    for payment in payments:
        owner = key(payment)
        if not owner or not pays_the_therapist(payment):
            continue
        current = chosen.get(owner)
        if current is None or _paid_at_key(payment) > _paid_at_key(current):
            chosen[owner] = payment
    return chosen


def _paid_at_key(payment) -> datetime:
    return to_nepal(payment.paidAt) if payment.paidAt else datetime.min


def _share(session, payment) -> Decimal:
    """The therapist's part of one session: the fee less the refunded fraction.

    A package payment covers many visits, so its refunds say nothing about this
    one and the fee stands.
    """
    fee = _quantize(_money(session.fee))
    if payment.sessionId != session.id:
        return fee
    paid = _money(payment.amount)
    refunded = _money(payment.amountRefunded or 0)
    if paid <= 0 or refunded <= 0:
        return fee
    kept = max(Decimal(0), paid - refunded)
    return _quantize(fee * kept / paid)


def _stamp(session, name: str) -> datetime | None:
    """A stored instant in Nepal time, or None when unset (anything that is not
    a datetime, such as a bare mock attribute, reads as unset)."""
    value = getattr(session, name, None)
    return to_nepal(value) if isinstance(value, datetime) else None


def _release(session, ended: datetime, release_line: datetime, hold: timedelta):
    """``(released, released_at)`` for one earned session at this moment."""
    confirmed = _stamp(session, "patientConfirmedAt")
    disputed = _stamp(session, "completionDisputedAt") is not None
    if confirmed is not None:
        # The confirmation is the release moment: early on purpose. Without a
        # dispute the hold would have released it anyway, so a confirmation
        # that came after the hold ended changes nothing.
        return True, confirmed if disputed else min(confirmed, ended + hold)
    if disputed:
        return False, None
    return ended <= release_line, ended + hold


def _visit_end(session) -> datetime:
    """When the visit ended in Nepal time; its date for one never ended."""
    return to_nepal(session.endedAt or session.date)


def earned_sessions(sessions, payments, now: datetime, hold_days: int) -> list[EarnedSession]:
    """Every completed session that earns the therapist money, in input order."""
    payment_of = _latest_online_payments(payments, lambda p: p.sessionId)
    package_payment_of = _latest_online_payments(
        payments, lambda p: getattr(p, "packagePurchaseId", None)
    )
    hold = timedelta(days=hold_days)
    release_line = to_nepal(now) - hold
    earned = []
    for session in sessions:
        payment = payment_of.get(session.id)
        package = getattr(session, "packagePurchaseId", None)
        if payment is None and package:
            payment = package_payment_of.get(package)
        if session.status != "COMPLETED" or payment is None:
            continue
        ended = _visit_end(session)
        released, released_at = _release(session, ended, release_line, hold)
        earned.append(
            EarnedSession(
                session_id=session.id,
                amount=_share(session, payment),
                ended_at=ended,
                released=released,
                released_at=released_at,
            )
        )
    return earned


def cash_sessions(sessions, payments, earned: list[EarnedSession]) -> list[CashSession]:
    """Completed visits the therapist was paid for outside the platform."""
    online = {e.session_id for e in earned}
    refunded = fully_refunded_sessions(payments)
    return [
        CashSession(session.id, _quantize(_money(session.fee or 0)), _visit_end(session))
        for session in sessions
        if session.status == "COMPLETED"
        and session.id not in online
        and session.id not in refunded
    ]


def _chart_months(now: datetime) -> list[str]:
    today = to_nepal(now)
    year, month = today.year, today.month
    months = []
    for _ in range(CHART_MONTHS):
        months.append(f"{year:04d}-{month:02d}")
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return months[::-1]


def _month_key(moment: datetime) -> str:
    return f"{moment.year:04d}-{moment.month:02d}"


def _active_bonuses(bonuses):
    return [b for b in bonuses or () if getattr(b, "status", "ACTIVE") == "ACTIVE"]


def _bonus_released(bonus, now: datetime) -> bool:
    return to_nepal(bonus.releaseAt) <= to_nepal(now)


def monthly_series(
    earned: list[EarnedSession], now: datetime, bonuses=(), cash: list[CashSession] = ()
) -> list[MonthTotal]:
    """The last six Nepal-time months, oldest first; the current one is partial.

    A bonus falls in the month it was earned (created), like a visit falls in
    the month it ended.
    """
    months = _chart_months(now)
    totals = {month: _ZERO for month in months}
    bonus_totals = {month: _ZERO for month in months}
    cash_totals = {month: _ZERO for month in months}
    for item in cash:
        key = _month_key(item.ended_at)
        if key in totals:
            totals[key] += item.amount
            cash_totals[key] += item.amount
    for item in earned:
        key = _month_key(item.ended_at)
        if key in totals:
            totals[key] += item.amount
    for bonus in _active_bonuses(bonuses):
        key = _month_key(to_nepal(bonus.createdAt))
        if key in totals:
            amount = _quantize(_money(bonus.amount))
            totals[key] += amount
            bonus_totals[key] += amount
    return [
        MonthTotal(
            m, totals[m], partial=(m == months[-1]), bonus=bonus_totals[m], cash=cash_totals[m]
        )
        for m in months
    ]


def compute_earnings(
    sessions, payments, requests, now: datetime, hold_days: int, bonuses=()
) -> EarningsBalance:
    """The whole picture: totals by state, what can be withdrawn, the chart.

    `totalEarned = withdrawn + inProgress + available` holds except where the
    clamp at zero applies (see the module note on refunds after a withdrawal).
    """
    earned = earned_sessions(sessions, payments, now, hold_days)
    cash = cash_sessions(sessions, payments, earned)
    total_earned = sum((e.amount for e in earned if e.released), _ZERO)
    on_hold = sum((e.amount for e in earned if not e.released), _ZERO)
    active = _active_bonuses(bonuses)
    bonus_earned = sum(
        (_quantize(_money(b.amount)) for b in active if _bonus_released(b, now)), _ZERO
    )
    bonus_on_hold = sum(
        (_quantize(_money(b.amount)) for b in active if not _bonus_released(b, now)), _ZERO
    )
    total_earned += bonus_earned
    on_hold += bonus_on_hold
    withdrawn = sum((_money(r.amount) for r in requests if r.status == "PAID"), _ZERO)
    in_progress = sum((_money(r.amount) for r in requests if r.status in _IN_PROGRESS), _ZERO)
    return EarningsBalance(
        total_earned=total_earned,
        on_hold=on_hold,
        withdrawn=withdrawn,
        in_progress=in_progress,
        available=max(_ZERO, total_earned - withdrawn - in_progress),
        monthly=monthly_series(earned, now, active, cash),
        bonus_earned=bonus_earned,
        bonus_on_hold=bonus_on_hold,
        cash_earned=sum((c.amount for c in cash), _ZERO),
    )
