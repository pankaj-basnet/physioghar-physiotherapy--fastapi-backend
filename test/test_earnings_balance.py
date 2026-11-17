from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

from app.services.earnings_balance import compute_earnings, earned_sessions

NOW = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)
HOLD = 7


def session(
    sid="s1",
    fee=1500.0,
    ended_at=NOW - timedelta(days=10),
    date=None,
    status="COMPLETED",
    package=None,
):
    return SimpleNamespace(
        id=sid,
        fee=fee,
        endedAt=ended_at,
        date=date or datetime(2026, 11, 1),
        status=status,
        packagePurchaseId=package,
    )


def payment(
    sid="s1",
    status="COMPLETED",
    method="ESEWA",
    provider="esewa",
    amount="1500.00",
    refunded="0",
    paid_at=NOW - timedelta(days=10),
    package=None,
):
    return SimpleNamespace(
        packagePurchaseId=package,
        sessionId=sid,
        status=status,
        method=method,
        provider=provider,
        amount=Decimal(amount),
        amountRefunded=Decimal(refunded),
        paidAt=paid_at,
    )


def request(amount, status):
    return SimpleNamespace(amount=Decimal(str(amount)), status=status)


def balance(sessions, payments, requests=(), now=NOW):
    return compute_earnings(sessions, payments, list(requests), now, HOLD)


class TestWhatCounts:
    def test_an_online_paid_completed_session_counts_its_fee(self):
        result = balance([session()], [payment()])
        assert result.total_earned == Decimal("1500.00")
        assert result.available == Decimal("1500.00")

    def test_cash_is_excluded(self):
        assert balance([session()], [payment(method="CASH", provider=None)]).total_earned == 0

    def test_cash_is_excluded_even_with_a_provider(self):
        assert balance([session()], [payment(method="cash", provider="esewa")]).total_earned == 0

    def test_manual_provider_is_excluded(self):
        assert balance([session()], [payment(provider="manual")]).total_earned == 0

    def test_a_missing_provider_is_excluded(self):
        assert balance([session()], [payment(provider=None)]).total_earned == 0

    def test_a_session_without_a_payment_is_excluded(self):
        assert balance([session()], []).total_earned == 0

    def test_a_payment_for_another_session_is_ignored(self):
        assert balance([session()], [payment(sid="other")]).total_earned == 0

    def test_unsettled_payments_are_excluded(self):
        for status in ("PENDING", "FAILED", "CANCELLED", "REFUNDED"):
            assert balance([session()], [payment(status=status)]).total_earned == 0, status

    def test_settled_and_refund_in_flight_payments_count(self):
        for status in ("COMPLETED", "REFUND_PENDING", "PARTIALLY_REFUNDED"):
            assert balance([session()], [payment(status=status)]).total_earned == Decimal(1500), status

    def test_a_session_that_is_not_completed_is_excluded(self):
        for status in ("SCHEDULED", "IN_PROGRESS", "CANCELLED"):
            assert balance([session(status=status)], [payment()]).total_earned == 0, status

    def test_the_fee_is_the_earning_not_the_payment_amount(self):
        # The platform fee rides on top of the fee: the invoice is bigger.
        result = balance([session(fee=1500.0)], [payment(amount="1650.00")])
        assert result.total_earned == Decimal("1500.00")

    def test_a_float_fee_is_converted_through_its_text(self):
        assert balance([session(fee=1234.56)], [payment()]).total_earned == Decimal("1234.56")
        assert balance([session(fee=0.1)], [payment()]).total_earned == Decimal("0.10")


class TestRefunds:
    def test_partial_refund_reduces_pro_rata(self):
        paid = payment(status="PARTIALLY_REFUNDED", amount="1650.00", refunded="825.00")
        assert balance([session(fee=1500.0)], [paid]).total_earned == Decimal("750.00")

    def test_refund_in_flight_with_money_already_returned_reduces_too(self):
        paid = payment(status="REFUND_PENDING", amount="1000.00", refunded="250.00")
        assert balance([session(fee=1000.0)], [paid]).total_earned == Decimal("750.00")

    def test_refund_larger_than_the_payment_never_goes_below_zero(self):
        paid = payment(status="PARTIALLY_REFUNDED", amount="1000.00", refunded="1200.00")
        assert balance([session()], [paid]).total_earned == Decimal("0.00")

    def test_a_zero_amount_payment_does_not_divide_by_zero(self):
        paid = payment(status="PARTIALLY_REFUNDED", amount="0", refunded="0")
        assert balance([session()], [paid]).total_earned == Decimal("1500.00")

    def test_pro_rata_rounds_half_up_to_two_decimals(self):
        paid = payment(status="PARTIALLY_REFUNDED", amount="3.00", refunded="1.00")
        assert balance([session(fee=1.0)], [paid]).total_earned == Decimal("0.67")


class TestSeveralPayments:
    def test_a_session_counts_once(self):
        pays = [payment(), payment(paid_at=NOW - timedelta(days=9))]
        assert balance([session()], pays).total_earned == Decimal("1500.00")

    def test_the_latest_paid_qualifying_payment_is_used(self):
        old = payment(status="PARTIALLY_REFUNDED", amount="1000.00", refunded="500.00",
                      paid_at=NOW - timedelta(days=12))
        new = payment(paid_at=NOW - timedelta(days=11))
        assert balance([session(fee=1000.0)], [old, new]).total_earned == Decimal("1000.00")
        assert balance([session(fee=1000.0)], [new, old]).total_earned == Decimal("1000.00")

    def test_a_later_payment_that_does_not_qualify_is_skipped(self):
        good = payment(paid_at=NOW - timedelta(days=12))
        later_cash = payment(method="CASH", provider=None, paid_at=NOW - timedelta(days=11))
        later_refunded = payment(status="REFUNDED", paid_at=NOW - timedelta(days=10))
        assert balance([session()], [good, later_cash, later_refunded]).total_earned == Decimal(1500)

    def test_a_payment_without_a_paid_time_loses_to_one_with(self):
        undated = payment(status="PARTIALLY_REFUNDED", amount="1000.00", refunded="500.00", paid_at=None)
        dated = payment()
        assert balance([session(fee=1000.0)], [undated, dated]).total_earned == Decimal("1000.00")


class TestHold:
    def test_released_exactly_at_the_hold_boundary(self):
        ended = NOW - timedelta(days=HOLD)
        result = balance([session(ended_at=ended)], [payment()])
        assert result.total_earned == Decimal(1500)
        assert result.on_hold == 0

    def test_one_second_inside_the_hold_is_on_hold(self):
        ended = NOW - timedelta(days=HOLD) + timedelta(seconds=1)
        result = balance([session(ended_at=ended)], [payment()])
        assert result.total_earned == 0
        assert result.on_hold == Decimal(1500)
        assert result.available == 0

    def test_a_visit_with_no_end_time_falls_back_to_its_date(self):
        # The date is Nepal wall-clock; now is Nov 20 11:45 there, so the line is Nov 13 11:45.
        old = session(ended_at=None, date=datetime(2026, 11, 13))
        assert balance([old], [payment()]).total_earned == Decimal(1500)
        recent = session(ended_at=None, date=datetime(2026, 11, 14))
        assert balance([recent], [payment()]).on_hold == Decimal(1500)

    def test_the_boundary_is_read_in_nepal_time(self):
        # Nov 13 06:00 UTC = 11:45 Nepal; now is Nov 20 06:00 UTC = 11:45 Nepal.
        assert balance([session(ended_at=datetime(2026, 11, 13, 6, 0, tzinfo=UTC))], [payment()]).on_hold == 0
        assert balance([session(ended_at=datetime(2026, 11, 13, 6, 1, tzinfo=UTC))], [payment()]).on_hold == Decimal(1500)

    def test_a_naive_stored_instant_is_taken_to_be_utc(self):
        naive = datetime(2026, 11, 1, 6, 0)
        assert balance([session(ended_at=naive)], [payment()]).total_earned == Decimal(1500)


class TestRequests:
    def sessions_and_payments(self):
        sessions = [session(sid=f"s{i}", fee=1000.0) for i in range(5)]
        pays = [payment(sid=f"s{i}", amount="1000.00") for i in range(5)]
        return sessions, pays

    def test_paid_is_withdrawn_and_leaves_the_balance(self):
        s, p = self.sessions_and_payments()
        result = balance(s, p, [request(2000, "PAID")])
        assert (result.total_earned, result.withdrawn, result.in_progress, result.available) == (
            Decimal(5000), Decimal(2000), Decimal(0), Decimal(3000),
        )

    def test_requested_and_approved_are_in_progress(self):
        s, p = self.sessions_and_payments()
        result = balance(s, p, [request(1000, "REQUESTED"), request(500, "APPROVED")])
        assert result.in_progress == Decimal(1500)
        assert result.available == Decimal(3500)

    def test_a_rejected_request_returns_to_available(self):
        s, p = self.sessions_and_payments()
        result = balance(s, p, [request(4000, "REJECTED")])
        assert result.withdrawn == 0 and result.in_progress == 0
        assert result.available == Decimal(5000)

    def test_identity_total_equals_withdrawn_in_progress_and_available(self):
        s, p = self.sessions_and_payments()
        result = balance(s, p, [request(1000, "PAID"), request(700, "REQUESTED"), request(300, "REJECTED")])
        assert result.total_earned == result.withdrawn + result.in_progress + result.available

    def test_available_clamps_at_zero_after_a_late_refund(self):
        s = [session(fee=1000.0)]
        refunded = payment(status="REFUNDED")
        result = balance(s, [refunded], [request(1000, "PAID")])
        assert result.total_earned == 0
        assert result.withdrawn == Decimal(1000)
        assert result.available == 0

    def test_on_hold_money_is_not_available(self):
        recent = session(sid="s9", fee=800.0, ended_at=NOW - timedelta(days=2))
        s, p = self.sessions_and_payments()
        result = balance(s + [recent], p + [payment(sid="s9", amount="800.00")])
        assert result.on_hold == Decimal(800)
        assert result.available == Decimal(5000)

    def test_everything_is_a_decimal(self):
        result = balance([session()], [payment()], [request(100, "PAID")])
        for value in (result.total_earned, result.on_hold, result.withdrawn, result.in_progress, result.available):
            assert isinstance(value, Decimal)

    def test_no_data_is_all_zero(self):
        result = balance([], [])
        assert result.available == result.total_earned == result.on_hold == 0
        assert len(result.monthly) == 6


class TestMonthly:
    def months(self, result):
        return [(m.month, m.amount, m.partial) for m in result.monthly]

    def test_six_months_oldest_first_and_only_the_last_is_partial(self):
        result = balance([], [])
        assert [m.month for m in result.monthly] == [
            "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11",
        ]
        assert [m.partial for m in result.monthly] == [False] * 5 + [True]

    def test_the_year_rolls_back(self):
        result = balance([], [], now=datetime(2027, 2, 10, tzinfo=UTC))
        assert [m.month for m in result.monthly] == [
            "2026-09", "2026-10", "2026-11", "2026-12", "2027-01", "2027-02",
        ]

    def test_released_and_on_hold_both_count_in_their_month(self):
        old = session(sid="a", fee=1000.0, ended_at=datetime(2026, 10, 10, 6, 0, tzinfo=UTC))
        held = session(sid="b", fee=500.0, ended_at=NOW - timedelta(days=1))
        result = balance([old, held], [payment(sid="a", amount="1000"), payment(sid="b", amount="500")])
        by_month = {m: a for m, a, _ in self.months(result)}
        assert by_month["2026-10"] == Decimal(1000)
        assert by_month["2026-11"] == Decimal(500)

    def test_a_visit_ending_just_after_nepal_midnight_belongs_to_the_new_month(self):
        # Oct 31 18:15 UTC is Nov 1 00:00 in Nepal.
        at_midnight = session(sid="a", fee=100.0, ended_at=datetime(2026, 10, 31, 18, 15, tzinfo=UTC))
        before = session(sid="b", fee=10.0, ended_at=datetime(2026, 10, 31, 18, 14, 59, tzinfo=UTC))
        result = balance(
            [at_midnight, before],
            [payment(sid="a", amount="100"), payment(sid="b", amount="10")],
        )
        by_month = {m: a for m, a, _ in self.months(result)}
        assert by_month["2026-11"] == Decimal(100)
        assert by_month["2026-10"] == Decimal(10)

    def test_sessions_older_than_six_months_are_left_out_of_the_chart_not_the_total(self):
        ancient = session(ended_at=datetime(2025, 1, 5, tzinfo=UTC))
        result = balance([ancient], [payment()])
        assert result.total_earned == Decimal(1500)
        assert sum(m.amount for m in result.monthly) == 0

    def test_cash_sessions_appear_in_the_chart_as_cash(self):
        result = balance([session()], [payment(method="CASH", provider=None)])
        assert sum(m.amount for m in result.monthly) == Decimal(1500)
        assert sum(m.cash for m in result.monthly) == Decimal(1500)

    def test_fully_refunded_sessions_do_not_appear_in_the_chart(self):
        result = balance([session()], [payment(status="REFUNDED", method="CASH", provider=None)])
        assert sum(m.amount for m in result.monthly) == 0

    def test_refunds_reduce_the_month_too(self):
        paid = payment(status="PARTIALLY_REFUNDED", amount="1500.00", refunded="750.00")
        result = balance([session()], [paid])
        assert sum(m.amount for m in result.monthly) == Decimal("750.00")


class TestEarnedSessions:
    def test_lists_each_earned_session_with_its_release_state(self):
        sessions = [
            session(sid="a", fee=1000.0, ended_at=NOW - timedelta(days=30)),
            session(sid="b", fee=500.0, ended_at=NOW - timedelta(days=1)),
            session(sid="c", fee=700.0),
        ]
        pays = [payment(sid="a", amount="1000"), payment(sid="b", amount="500")]
        earned = earned_sessions(sessions, pays, NOW, HOLD)
        assert [(e.session_id, e.amount, e.released) for e in earned] == [
            ("a", Decimal("1000.00"), True),
            ("b", Decimal("500.00"), False),
        ]


class TestPackageVisits:
    """A package is paid once, up front; each completed visit earns its own fee."""

    def test_a_visit_of_an_online_paid_package_earns_its_fee(self):
        visits = [session("v1", package="pk1"), session("v2", package="pk1")]
        paid = payment(sid=None, package="pk1", amount="3100.00")
        result = balance(visits, [paid])
        assert result.total_earned == Decimal("3000.00")

    def test_a_cash_package_is_excluded(self):
        paid = payment(sid=None, package="pk1", method="CASH", provider=None)
        assert balance([session("v1", package="pk1")], [paid]).total_earned == 0

    def test_unsettled_or_fully_refunded_package_payments_are_excluded(self):
        for status in ("PENDING", "FAILED", "CANCELLED", "REFUNDED"):
            paid = payment(sid=None, package="pk1", status=status)
            assert balance([session("v1", package="pk1")], [paid]).total_earned == 0, status

    def test_the_refund_of_unused_visits_does_not_take_from_a_completed_one(self):
        # 4 visits paid 6000; 2 unused were refunded 3000; the 2 done keep their fee.
        done = [session("v1", package="pk1"), session("v2", package="pk1")]
        paid = payment(
            sid=None, package="pk1", status="PARTIALLY_REFUNDED", amount="6000.00", refunded="3000.00"
        )
        assert balance(done, [paid]).total_earned == Decimal("3000.00")

    def test_another_purchase_payment_is_ignored(self):
        paid = payment(sid=None, package="other")
        assert balance([session("v1", package="pk1")], [paid]).total_earned == 0

    def test_a_visit_still_on_hold_is_held_like_any_other(self):
        fresh = session("v1", package="pk1", ended_at=NOW - timedelta(days=2))
        result = balance([fresh], [payment(sid=None, package="pk1")])
        assert result.total_earned == 0
        assert result.on_hold == Decimal("1500.00")


def bonus(amount="1000", release_at=NOW - timedelta(days=1), created_at=None, status="ACTIVE"):
    return SimpleNamespace(
        amount=Decimal(amount),
        releaseAt=release_at,
        createdAt=created_at or NOW - timedelta(days=8),
        status=status,
    )


class TestReferralBonuses:
    def _with(self, bonuses, requests=()):
        return compute_earnings([], [], list(requests), NOW, HOLD, bonuses)

    def test_a_released_bonus_is_withdrawable(self):
        result = self._with([bonus("1000")])
        assert result.total_earned == Decimal("1000.00")
        assert result.bonus_earned == Decimal("1000.00")
        assert result.available == Decimal("1000.00")
        assert result.on_hold == Decimal("0.00")

    def test_a_held_bonus_is_on_hold_not_available(self):
        result = self._with([bonus("500", release_at=NOW + timedelta(days=3))])
        assert result.total_earned == Decimal("0.00")
        assert result.on_hold == Decimal("500.00")
        assert result.bonus_on_hold == Decimal("500.00")
        assert result.available == Decimal("0.00")

    def test_a_reversed_bonus_never_counts(self):
        result = self._with([bonus("1000", status="REVERSED")])
        assert result.total_earned == Decimal("0.00")
        assert result.on_hold == Decimal("0.00")

    def test_bonuses_add_to_session_earnings_and_payouts_draw_on_both(self):
        result = compute_earnings(
            [session()], [payment()], [request(2000, "PAID")], NOW, HOLD, [bonus("1000")]
        )
        assert result.total_earned == Decimal("2500.00")
        assert result.available == Decimal("500.00")

    def test_the_chart_puts_a_bonus_in_the_month_it_was_earned(self):
        result = self._with([bonus("1000", created_at=NOW - timedelta(hours=1))])
        current = result.monthly[-1]
        assert current.amount == Decimal("1000.00")
        assert current.bonus == Decimal("1000.00")

    def test_no_bonuses_argument_keeps_the_old_behaviour(self):
        result = compute_earnings([session()], [payment()], [], NOW, HOLD)
        assert result.total_earned == Decimal("1500.00")
        assert result.bonus_earned == Decimal("0.00")


class TestCashEarned:
    def test_a_cash_paid_completed_session_counts_as_cash_not_withdrawable(self):
        result = balance([session()], [payment(method="CASH", provider="manual")])
        assert result.cash_earned == Decimal("1500.00")
        assert result.total_earned == result.available == 0

    def test_a_completed_session_with_no_payment_counts_as_cash(self):
        assert balance([session()], []).cash_earned == Decimal("1500.00")

    def test_cash_has_no_hold(self):
        recent = session(ended_at=NOW - timedelta(days=1))
        result = balance([recent], [payment(method="CASH", provider="manual")])
        assert result.cash_earned == Decimal("1500.00")
        assert result.on_hold == 0

    def test_online_paid_sessions_are_not_double_counted_as_cash(self):
        assert balance([session()], [payment()]).cash_earned == 0

    def test_online_paid_sessions_still_on_hold_are_not_cash(self):
        recent = session(ended_at=NOW - timedelta(days=1))
        assert balance([recent], [payment()]).cash_earned == 0

    def test_fully_refunded_and_unfinished_sessions_are_not_cash(self):
        refunded = payment(status="REFUNDED", method="CASH", provider="manual")
        assert balance([session()], [refunded]).cash_earned == 0
        assert balance([session(status="SCHEDULED")], []).cash_earned == 0

    def test_cash_does_not_change_the_withdrawable_ledger(self):
        online = session("s1", fee=1000.0)
        cash = session("s2", fee=500.0)
        result = balance([online, cash], [payment("s1", amount="1000.00")], [request(400, "PAID")])
        assert result.total_earned == Decimal("1000.00")
        assert result.cash_earned == Decimal("500.00")
        assert result.available == Decimal("600.00")
