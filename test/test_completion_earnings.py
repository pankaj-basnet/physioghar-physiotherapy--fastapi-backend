"""SCRUM-130: what the patient's word does to a therapist's earnings.

A confirmed visit is released at once. An unanswered one is released after the
hold, as it always was. A disputed one that nobody confirmed is never released.
"""

from datetime import timedelta
from decimal import Decimal

from app.services.earnings_balance import compute_earnings, earned_sessions

from .test_earnings_balance import HOLD, NOW, balance, payment, request, session

D = Decimal


def _visit(sid="s1", *, ended_days_ago, confirmed_days_ago=None, disputed_days_ago=None, fee=1500.0):
    visit = session(sid, fee=fee, ended_at=NOW - timedelta(days=ended_days_ago))
    if confirmed_days_ago is not None:
        visit.patientConfirmedAt = NOW - timedelta(days=confirmed_days_ago)
    if disputed_days_ago is not None:
        visit.completionDisputedAt = NOW - timedelta(days=disputed_days_ago)
    return visit


def _earned(visit, now=NOW):
    return earned_sessions([visit], [payment(visit.id)], now, HOLD)[0]


class TestRelease:
    def test_a_confirmation_releases_a_visit_still_inside_the_hold(self):
        visit = _visit(ended_days_ago=1, confirmed_days_ago=0)

        assert _earned(visit).released is True

    def test_without_a_confirmation_the_same_visit_is_still_on_hold(self):
        assert _earned(_visit(ended_days_ago=1)).released is False

    def test_an_unconfirmed_visit_is_released_when_the_hold_ends(self):
        assert _earned(_visit(ended_days_ago=HOLD)).released is True
        assert _earned(_visit(ended_days_ago=HOLD - 1)).released is False

    def test_a_disputed_visit_is_never_released_however_long_it_waits(self):
        for days in (1, HOLD, HOLD + 1, 365):
            assert _earned(_visit(ended_days_ago=days, disputed_days_ago=0)).released is False

    def test_a_confirmation_beats_a_dispute_an_admin_overrode(self):
        visit = _visit(ended_days_ago=3, disputed_days_ago=2, confirmed_days_ago=0)

        assert _earned(visit).released is True

    def test_a_visit_with_no_answer_behaves_as_it_did_before_the_feature(self):
        # The legacy shape: neither attribute exists on the row at all.
        legacy = session("s1", ended_at=NOW - timedelta(days=10))
        assert not hasattr(legacy, "patientConfirmedAt")

        assert _earned(legacy).released is True
        assert _earned(session("s1", ended_at=NOW - timedelta(days=2))).released is False

    def test_the_release_moment_is_the_confirmation_when_it_came_first(self):
        visit = _visit(ended_days_ago=1, confirmed_days_ago=0)
        earned = _earned(visit)

        # 2026-11-20 06:00 UTC is 11:45 Nepal time.
        assert earned.released_at == _nepal(NOW)

    def test_a_late_confirmation_does_not_move_the_release_later(self):
        visit = _visit(ended_days_ago=10, confirmed_days_ago=0)

        assert _earned(visit).released_at == _nepal(NOW - timedelta(days=10)) + timedelta(
            days=HOLD
        )

    def test_a_confirmation_after_a_dispute_releases_at_the_confirmation(self):
        visit = _visit(ended_days_ago=30, disputed_days_ago=20, confirmed_days_ago=0)

        assert _earned(visit).released_at == _nepal(NOW)

    def test_an_unconfirmed_visit_is_released_at_the_end_of_its_hold(self):
        visit = _visit(ended_days_ago=1)

        assert _earned(visit).released_at == _nepal(NOW - timedelta(days=1)) + timedelta(days=HOLD)

    def test_a_disputed_visit_has_no_release_moment(self):
        assert _earned(_visit(ended_days_ago=1, disputed_days_ago=0)).released_at is None


def _nepal(moment):
    from app.clock import to_nepal

    return to_nepal(moment)


class TestBalance:
    def test_a_confirmed_visit_moves_from_hold_to_available_at_once(self):
        visit = _visit(ended_days_ago=1, confirmed_days_ago=0)

        result = balance([visit], [payment("s1")])

        assert result.total_earned == D("1500.00")
        assert result.on_hold == D("0.00")
        assert result.available == D("1500.00")

    def test_an_unconfirmed_recent_visit_waits_in_hold(self):
        result = balance([_visit(ended_days_ago=1)], [payment("s1")])

        assert result.total_earned == D("0.00")
        assert result.on_hold == D("1500.00")
        assert result.available == D("0.00")

    def test_a_disputed_old_visit_stays_in_hold_and_out_of_the_balance(self):
        result = balance([_visit(ended_days_ago=30, disputed_days_ago=29)], [payment("s1")])

        assert result.total_earned == D("0.00")
        assert result.on_hold == D("1500.00")
        assert result.available == D("0.00")

    def test_the_admin_confirming_a_dispute_frees_the_money(self):
        visit = _visit(ended_days_ago=30, disputed_days_ago=29)
        assert balance([visit], [payment("s1")]).available == D("0.00")

        visit.patientConfirmedAt = NOW

        freed = balance([visit], [payment("s1")])
        assert freed.available == D("1500.00")
        assert freed.on_hold == D("0.00")

    def test_the_balance_invariant_holds_with_a_mix_of_answers(self):
        sessions = [
            _visit("early", ended_days_ago=1, confirmed_days_ago=0, fee=1000.0),
            _visit("held", ended_days_ago=2, fee=2000.0),
            _visit("old", ended_days_ago=20, fee=3000.0),
            _visit("disputed", ended_days_ago=20, disputed_days_ago=19, fee=4000.0),
            _visit("fixed", ended_days_ago=20, disputed_days_ago=19, confirmed_days_ago=1, fee=500.0),
        ]
        payments = [payment(s.id, amount=str(int(s.fee))) for s in sessions]
        requests = [request(1200, "PAID"), request(800, "REQUESTED"), request(300, "REJECTED")]

        result = balance(sessions, payments, requests)

        assert result.total_earned == D("1000.00") + D("3000.00") + D("500.00")
        assert result.on_hold == D("2000.00") + D("4000.00")
        assert result.withdrawn == D("1200")
        assert result.in_progress == D("800")
        assert result.total_earned == result.withdrawn + result.in_progress + result.available

    def test_the_monthly_series_counts_each_visit_in_the_month_it_ended(self):
        # Early release changes when money is available, not when the visit was.
        confirmed_early = _visit("a", ended_days_ago=1, confirmed_days_ago=0)
        held = _visit("b", ended_days_ago=1)
        disputed = _visit("c", ended_days_ago=1, disputed_days_ago=0)
        last_month = _visit("d", ended_days_ago=25, confirmed_days_ago=24)

        result = balance(
            [confirmed_early, held, disputed, last_month],
            [payment(s.id) for s in (confirmed_early, held, disputed, last_month)],
        )

        by_month = {m.month: m.amount for m in result.monthly}
        assert by_month["2026-11"] == D("4500.00")
        assert by_month["2026-10"] == D("1500.00")
        assert sum(by_month.values()) == D("6000.00")

    def test_a_cash_visit_never_earns_whatever_the_patient_says(self):
        visit = _visit(ended_days_ago=1, confirmed_days_ago=0)

        result = balance([visit], [payment("s1", method="CASH", provider="cash")])

        assert result.total_earned == D("0.00")
        assert result.on_hold == D("0.00")

    def test_a_refunded_visit_is_not_revived_by_a_confirmation(self):
        visit = _visit(ended_days_ago=1, confirmed_days_ago=0)

        result = balance([visit], [payment("s1", status="REFUNDED")])

        assert result.total_earned == D("0.00")

    def test_compute_earnings_takes_the_same_path(self):
        visit = _visit(ended_days_ago=1, confirmed_days_ago=0)

        direct = compute_earnings([visit], [payment("s1")], [], NOW, HOLD)

        assert direct.available == D("1500.00")
