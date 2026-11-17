"""Package purchases and reward vouchers: the rules that protect money."""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import package_purchase as pp
from app.services import rewards


class TestVisitDates:
    def test_two_weeks_four_days_gives_the_flows_eight_visits(self):
        start = date(2026, 11, 9)  # a Monday
        dates = pp.visit_dates(start, 2, ["Mon", "Tue", "Thu", "Fri"], 8)
        assert len(dates) == 8
        assert dates[0] == start
        assert dates[-1] == date(2026, 11, 20)

    def test_a_midweek_start_still_fits_every_visit(self):
        start = date(2026, 11, 11)  # a Wednesday
        assert len(pp.visit_dates(start, 2, ["Mon", "Tue", "Thu", "Fri"], 8)) == 8

    def test_only_what_is_left_is_scheduled(self):
        assert len(pp.visit_dates(date(2026, 11, 9), 2, ["Mon", "Tue"], 3)) == 3


class TestVoucherDiscount:
    @pytest.mark.parametrize(
        "kind,value,base,expected",
        [
            ("PERCENT", 10, 11000, 1100),
            ("AMOUNT", 200, 1500, 200),
            ("AMOUNT", 200, 100, 100),
            ("FREE_SESSION", 0, 1500, 1500),
        ],
    )
    def test_amounts(self, kind, value, base, expected):
        assert rewards.voucher_discount(NS(kind=kind, value=value), base) == expected


def _voucher(**over):
    data = dict(
        userId="u1", status="ACTIVE", scope="PACKAGE",
        expiresAt=datetime.now(timezone.utc) + timedelta(days=1),
    )
    return NS(**{**data, **over})


class TestUsableVoucher:
    @pytest.mark.parametrize(
        "over,usable",
        [
            ({}, True),
            ({"userId": "someone-else"}, False),
            ({"status": "USED"}, False),
            ({"scope": "SESSION"}, False),
            ({"expiresAt": datetime.now(timezone.utc) - timedelta(days=1)}, False),
        ],
    )
    @pytest.mark.asyncio
    async def test_rules(self, over, usable):
        db = MagicMock()
        db.rewardvoucher.find_unique = AsyncMock(return_value=_voucher(**over))
        found = await rewards.find_usable_voucher(db, "u1", "pg10-abc", "PACKAGE")
        assert (found is not None) is usable

    @pytest.mark.asyncio
    async def test_a_voucher_is_claimed_only_once(self):
        db = MagicMock()
        db.rewardvoucher.update_many = AsyncMock(return_value=0)
        assert await rewards.claim_voucher(db, "v1", "SESSION", "s1") is False


class TestRedeem:
    @pytest.mark.asyncio
    async def test_too_few_points_creates_nothing(self, monkeypatch):
        monkeypatch.setattr(rewards, "mature_pending", AsyncMock())
        monkeypatch.setattr(rewards, "get_balance", AsyncMock(return_value={"balance": 100}))
        db = MagicMock()
        db.setting.find_unique = AsyncMock(return_value=None)
        db.rewardvoucher.create = AsyncMock()

        voucher, _, error = await rewards.redeem_reward(db, "u1", "package-10")

        assert voucher is None and "500 more" in error
        db.rewardvoucher.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_disabled_reward_cannot_be_redeemed(self):
        db = MagicMock()
        db.setting.find_unique = AsyncMock(return_value=None)
        _, _, error = await rewards.redeem_reward(db, "u1", "shop-500")
        assert error == "This reward is not available."


def _purchase(**over):
    data = dict(
        id="pp1", paymentId="pay1", status=pp.PENDING_PAYMENT, price=11000,
        sessions=[], sessionsTotal=8,
    )
    return NS(**{**data, **over})


def _db(purchase):
    db = MagicMock()
    db.packagepurchase.find_unique = AsyncMock(return_value=purchase)
    db.packagepurchase.update = AsyncMock()
    db.rewardvoucher.update_many = AsyncMock(return_value=0)
    db.refund.find_first = AsyncMock(return_value=None)
    db.refund.create = AsyncMock(return_value=NS(id="r1"))
    db.adminnotification.create = AsyncMock()
    return db


PAYMENT = NS(
    id="pay1", packagePurchaseId="pp1", sessionId=None, userId="u1",
    amount=11000, amountRefunded=0,
)


class TestSettlement:
    @pytest.mark.asyncio
    async def test_a_paid_hold_becomes_active(self):
        db = _db(_purchase())
        assert await pp.activate_after_payment(db, PAYMENT) == "COMPLETED"
        data = db.packagepurchase.update.await_args.kwargs["data"]
        assert data["status"] == pp.ACTIVE
        # No catalogue row to read: the default two months apply.
        assert data["expiresAt"] == pp.add_months(data["purchasedAt"], 2)

    @pytest.mark.asyncio
    async def test_a_second_confirmation_changes_nothing(self):
        db = _db(_purchase(status=pp.ACTIVE))
        assert await pp.activate_after_payment(db, PAYMENT) is None
        db.packagepurchase.update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_money_for_a_released_hold_opens_a_refund(self):
        db = _db(_purchase(status=pp.CART, paymentId=None))
        assert await pp.activate_after_payment(db, PAYMENT) == "REFUND_REQUIRED"
        db.refund.create.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_failed_payment_returns_it_to_the_cart_and_frees_the_voucher(self):
        db = _db(_purchase())
        await pp.release_after_failure(db, PAYMENT)
        assert db.packagepurchase.update.await_args.kwargs["data"]["status"] == pp.CART
        db.rewardvoucher.update_many.assert_awaited_once()


class TestSchedulingIsAllOrNothing:
    @pytest.mark.asyncio
    async def test_a_clash_cancels_the_visits_already_made(self, monkeypatch):
        monkeypatch.setattr(pp, "is_eligible_therapist", AsyncMock(return_value=True))
        monkeypatch.setattr(pp, "open_times", AsyncMock(return_value=["15:00"]))
        monkeypatch.setattr(
            pp,
            "create_session",
            AsyncMock(side_effect=[{"id": "s1"}, {"id": "s2"}, ValueError("CONFLICT")]),
        )
        db = MagicMock()
        db.session.update = AsyncMock()
        purchase = _purchase(
            status=pp.ACTIVE, weeks=2, sessionsPerWeek=4, userId="u1"
        )

        with pytest.raises(pp.SlotUnavailable):
            await pp.schedule_visits(
                db, purchase, therapist_id="t1", start=date(2099, 11, 9),
                weekdays=["Mon", "Tue", "Thu", "Fri"], time="15:00",
                address="Kathmandu", landmark=None, health_condition=None,
            )

        assert db.session.update.await_count == 2

    @pytest.mark.asyncio
    async def test_the_wrong_number_of_days_is_refused(self):
        purchase = _purchase(status=pp.ACTIVE, weeks=2, sessionsPerWeek=4)
        with pytest.raises(ValueError, match="4 visit days"):
            await pp.schedule_visits(
                MagicMock(), purchase, therapist_id="t1", start=date(2099, 11, 9),
                weekdays=["Mon"], time="15:00", address="x", landmark=None,
                health_condition=None,
            )

    def test_cancelled_visits_can_be_scheduled_again(self):
        purchase = _purchase(sessions=[NS(status="CANCELLED"), NS(status="SCHEDULED")])
        assert pp.remaining_to_schedule(purchase) == 7


class TestTherapistsMatchThePackage:
    @pytest.mark.asyncio
    async def test_only_qualified_specialties_are_offered(self):
        db = MagicMock()
        db.therapist.find_many = AsyncMock(return_value=[])
        await pp.bookable_therapists(db, ["Neurological", "Geriatric & neuro"])
        where = db.therapist.find_many.await_args.kwargs["where"]
        assert where["OR"] == [
            {"specialty": {"equals": "Neurological", "mode": "insensitive"}},
            {"specialty": {"equals": "Geriatric & neuro", "mode": "insensitive"}},
        ]

    @pytest.mark.asyncio
    async def test_a_package_without_specialties_offers_everyone(self):
        db = MagicMock()
        db.therapist.find_many = AsyncMock(return_value=[])
        await pp.bookable_therapists(db, [])
        assert "OR" not in db.therapist.find_many.await_args.kwargs["where"]

    @pytest.mark.asyncio
    async def test_a_purchase_reads_its_packages_specialties(self):
        db = MagicMock()
        db.package.find_unique = AsyncMock(return_value=NS(specialties=["Neurological", " "]))
        assert await pp.package_specialties(db, NS(packageId="p1")) == ["Neurological"]
        assert await pp.package_specialties(db, NS(packageId=None)) == []

    @pytest.mark.asyncio
    async def test_an_unqualified_therapist_cannot_be_booked(self, monkeypatch):
        monkeypatch.setattr(pp, "is_eligible_therapist", AsyncMock(return_value=False))
        purchase = _purchase(status=pp.ACTIVE, weeks=2, sessionsPerWeek=4)
        with pytest.raises(ValueError, match="doesn't deliver this package"):
            await pp.schedule_visits(
                MagicMock(), purchase, therapist_id="t9", start=date(2099, 11, 9),
                weekdays=["Mon", "Tue", "Thu", "Fri"], time="15:00", address="x",
                landmark=None, health_condition=None,
            )


class TestManageCatalogue:
    @staticmethod
    def _package(**over):
        now = datetime(2026, 11, 1, tzinfo=timezone.utc)
        base = dict(
            id="p1", name="Knee", tag="Post-surgery", icon="Brain", price=5500,
            cadence="per week", blurb="Recovery", points=[],
            durationOptions=[{"weeks": 2, "sessions": 8, "sessionsPerWeek": 4, "price": 11000}],
            weeklyPlan=[{"title": "Week 1", "description": "Mobilise"}],
            featured=False, sortOrder=0, isActive=False, createdAt=now, updatedAt=now,
        )
        return NS(**{**base, **over})

    def test_admins_also_see_hidden_packages(self, admin_client, mock_db):
        mock_db.package.find_many = AsyncMock(return_value=[self._package()])
        mock_db.package.count = AsyncMock(return_value=1)

        response = admin_client.get("/api/v1/packages/manage")

        assert response.status_code == 200
        assert response.json()["packages"][0]["isActive"] is False
        assert mock_db.package.find_many.call_args.kwargs["where"] == {}

    def test_patients_cannot_list_it(self, patient_client):
        assert patient_client.get("/api/v1/packages/manage").status_code == 403

    def test_the_public_list_still_hides_them(self, client, mock_db):
        mock_db.package.find_many = AsyncMock(return_value=[])
        mock_db.package.count = AsyncMock(return_value=0)

        client.get("/api/v1/packages")

        assert mock_db.package.find_many.call_args.kwargs["where"] == {"isActive": True}


# -- Expiry -------------------------------------------------------------------


NOW = datetime(2027, 1, 20, 9, 0, tzinfo=timezone.utc)
EXPIRED_AT = datetime(2027, 1, 17, 6, 0, tzinfo=timezone.utc)


def _visit(id_, day, status="SCHEDULED"):
    return NS(id=id_, date=datetime(2027, 1, day), status=status)


class TestValidityDates:
    @pytest.mark.parametrize(
        "start,months,expected",
        [
            (datetime(2026, 11, 17), 2, datetime(2027, 1, 17)),
            (datetime(2027, 1, 31), 1, datetime(2027, 2, 28)),
            (datetime(2028, 1, 31), 1, datetime(2028, 2, 29)),
            (datetime(2026, 12, 15), 12, datetime(2027, 12, 15)),
        ],
    )
    def test_add_months_keeps_the_day_or_clamps_to_month_end(self, start, months, expected):
        assert pp.add_months(start, months) == expected

    @pytest.mark.asyncio
    async def test_paying_fixes_the_expiry_from_the_packages_validity(self):
        db = MagicMock()
        db.package.find_unique = AsyncMock(return_value=NS(validityMonths=3))
        now = datetime(2026, 11, 17, 10, 0, tzinfo=timezone.utc)
        fields = await pp.paid_fields(db, NS(packageId="p1"), now)
        assert fields == {
            "purchasedAt": now,
            "expiresAt": datetime(2027, 2, 17, 10, 0, tzinfo=timezone.utc),
        }

    @pytest.mark.asyncio
    async def test_a_deleted_package_falls_back_to_two_months(self):
        db = MagicMock()
        db.package.find_unique = AsyncMock(return_value=None)
        assert await pp.validity_months(db, NS(packageId="gone")) == 2

    def test_nothing_is_left_to_schedule_once_expired(self):
        purchase = _purchase(status=pp.ACTIVE, expiresAt=EXPIRED_AT)
        assert pp.schedulable_count(purchase, NOW) == 0
        assert pp.schedulable_count(_purchase(status=pp.ACTIVE), NOW) == 8


class TestSchedulingInsideValidity:
    @pytest.mark.asyncio
    async def test_visits_that_would_run_past_the_expiry_are_refused(self):
        purchase = _purchase(
            status=pp.ACTIVE, weeks=2, sessionsPerWeek=4,
            expiresAt=datetime(2099, 11, 15, tzinfo=timezone.utc),
        )
        with pytest.raises(ValueError, match="valid until 14 Nov 2099"):
            await pp.schedule_visits(
                MagicMock(), purchase, therapist_id="t1", start=date(2099, 11, 9),
                weekdays=["Mon", "Tue", "Thu", "Fri"], time="15:00", address="x",
                landmark=None, health_condition=None,
            )

    @pytest.mark.asyncio
    async def test_an_expired_package_cannot_be_scheduled(self):
        purchase = _purchase(status=pp.EXPIRED, weeks=2, sessionsPerWeek=4)
        with pytest.raises(ValueError, match="expired"):
            await pp.schedule_visits(
                MagicMock(), purchase, therapist_id="t1", start=date(2099, 11, 9),
                weekdays=["Mon", "Tue", "Thu", "Fri"], time="15:00", address="x",
                landmark=None, health_condition=None,
            )

    @pytest.mark.asyncio
    async def test_options_refuse_a_start_that_overruns_the_expiry(self):
        purchase = _purchase(
            status=pp.ACTIVE, weeks=2, sessionsPerWeek=4,
            expiresAt=datetime(2099, 11, 15, tzinfo=timezone.utc),
        )
        with pytest.raises(ValueError, match="earlier start date"):
            await pp.schedule_options(
                MagicMock(), purchase, None, date(2099, 11, 9), ["Mon", "Tue", "Thu", "Fri"]
            )


class TestExpiry:
    @pytest.fixture
    def side_effects(self, monkeypatch):
        from app.services import notification_events, session_lifecycle

        calls = NS(
            expired=AsyncMock(),
            cancelled=AsyncMock(),
            after=AsyncMock(return_value=[]),
        )
        monkeypatch.setattr(notification_events, "notify_package_expired", calls.expired)
        monkeypatch.setattr(notification_events, "notify_session_cancelled", calls.cancelled)
        monkeypatch.setattr(session_lifecycle, "after_status_change", calls.after)
        return calls

    @staticmethod
    def _db(purchases, *, claimed=1, payment=None):
        db = MagicMock()
        db.packagepurchase.find_many = AsyncMock(return_value=purchases)
        db.packagepurchase.update_many = AsyncMock(return_value=claimed)
        db.session.update_many = AsyncMock(return_value=1)
        db.payment.find_unique = AsyncMock(return_value=payment)
        return db

    @pytest.mark.asyncio
    async def test_it_forfeits_the_rest_and_calls_off_visits_from_the_expiry_day(
        self, side_effects
    ):
        purchase = _purchase(
            status=pp.ACTIVE, userId="u1", packageName="Knee", expiresAt=EXPIRED_AT,
            sessionsTotal=4,
            sessions=[
                _visit("done", 5, "COMPLETED"),
                _visit("overdue", 12),  # before expiry: left for the therapist
                _visit("on-the-day", 17),
                _visit("after", 19),
            ],
        )
        db = self._db([purchase])

        assert await pp.expire_overdue_packages(db, NOW) == 1

        assert db.packagepurchase.update_many.await_args.kwargs == {
            "where": {"id": "pp1", "status": pp.ACTIVE},
            "data": {"status": pp.EXPIRED},
        }
        cancelled = [c.kwargs["where"]["id"] for c in db.session.update_many.await_args_list]
        assert cancelled == ["on-the-day", "after"]
        assert side_effects.cancelled.await_count == 2
        side_effects.expired.assert_awaited_once_with(db, purchase, unused=3)
        # Money was collected at the first visit: no refund, nothing cancelled.
        db.payment.find_unique.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_purchase_already_claimed_elsewhere_is_left_alone(self, side_effects):
        purchase = _purchase(status=pp.ACTIVE, expiresAt=EXPIRED_AT, sessions=[_visit("a", 19)])
        db = self._db([purchase], claimed=0)

        assert await pp.expire_overdue_packages(db, NOW) == 0

        db.session.update_many.assert_not_awaited()
        side_effects.expired.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_uncollected_cash_is_cancelled_when_no_visit_happened(
        self, side_effects, monkeypatch
    ):
        from app.services.payments import state

        transition = AsyncMock(return_value=(None, True))
        monkeypatch.setattr(state, "transition_payment", transition)
        payment = NS(id="pay1", status="PENDING")
        purchase = _purchase(status=pp.ACTIVE, expiresAt=EXPIRED_AT, userId="u1", packageName="K")
        db = self._db([purchase], payment=payment)

        await pp.expire_overdue_packages(db, NOW)

        assert transition.await_args.args[1:3] == (payment, "CANCELLED")
        side_effects.expired.assert_awaited_once_with(db, purchase, unused=8)

    @pytest.mark.asyncio
    async def test_a_failing_lookup_never_raises(self):
        db = MagicMock()
        db.packagepurchase.find_many = AsyncMock(side_effect=RuntimeError("db down"))
        assert await pp.expire_overdue_packages(db, NOW) == 0
