"""A cancelled booking owes its money back, and a payment says what it paid for."""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import package_purchase as pp
from app.services.payment import therapy_details
from app.services.payments import booking
from app.services.session import resolve_session_request
from app.services.session_lifecycle import open_refund_cases_for_paid_session

NOW = datetime(2026, 11, 10, 9, 0)


def _payment(**over):
    data = dict(
        id="pay-1", userId="patient-1", amount=Decimal("1000"), amountRefunded=Decimal("0"),
        status="COMPLETED", method="ESEWA", sessionId="s1", packagePurchaseId=None,
        currency="NPR", platformFee=Decimal("0"), createdAt=NOW, updatedAt=NOW,
    )
    return NS(**{**data, **over})


def _db():
    db = MagicMock()
    db.refund.find_first = AsyncMock(return_value=None)
    db.refund.create = AsyncMock(side_effect=lambda data: NS(id="refund-1", **data))
    db.adminnotification.create = AsyncMock()
    return db


@pytest.fixture
def notified(monkeypatch):
    spy = AsyncMock()
    monkeypatch.setattr("app.services.notification_events.notify_refund_opened", spy)
    monkeypatch.setattr("app.services.notification.log_admin_notification", AsyncMock())
    return spy


class TestOpenRefundCase:
    async def test_refunds_all_that_is_held_and_tells_the_patient(self, notified):
        db = _db()
        refund = await booking.open_refund_case(db, _payment())
        assert refund.amount == Decimal("1000")
        assert refund.status == "PENDING"
        notified.assert_awaited_once()
        assert notified.await_args.kwargs["patient_user_id"] == "patient-1"

    async def test_an_open_case_is_not_duplicated(self, notified):
        db = _db()
        db.refund.find_first.return_value = NS(id="already")
        assert (await booking.open_refund_case(db, _payment())).id == "already"
        db.refund.create.assert_not_awaited()
        notified.assert_not_awaited()

    async def test_only_open_cases_block_a_new_one(self, notified):
        db = _db()
        await booking.open_refund_case(db, _payment())
        where = db.refund.find_first.await_args.kwargs["where"]
        assert "COMPLETED" not in where["status"]["in"]
        assert "PENDING" in where["status"]["in"]

    async def test_the_remainder_of_a_partial_refund_is_owed(self, notified):
        db = _db()
        payment = _payment(amountRefunded=Decimal("300"), status="PARTIALLY_REFUNDED")
        assert (await booking.open_refund_case(db, payment)).amount == Decimal("700")

    async def test_a_smaller_amount_can_be_asked_for(self, notified):
        db = _db()
        refund = await booking.open_refund_case(db, _payment(), amount=Decimal("250"))
        assert refund.amount == Decimal("250.00")

    async def test_never_more_than_is_held(self, notified):
        db = _db()
        refund = await booking.open_refund_case(db, _payment(), amount=Decimal("5000"))
        assert refund.amount == Decimal("1000")

    async def test_a_failed_notice_still_returns_the_case(self, notified):
        notified.side_effect = RuntimeError("feed down")
        assert (await booking.open_refund_case(_db(), _payment())).id == "refund-1"


class TestAdminOpensARefund:
    URL = "/api/v1/admin/payments/pay-1/refund"

    def _setup(self, mock_db, payment):
        mock_db.payment.find_unique.return_value = payment
        mock_db.refundtransaction.find_many = AsyncMock(return_value=[])
        mock_db.refund.create.side_effect = lambda data: NS(id="refund-1", **data)

    def test_opens_a_case_and_moves_no_money(self, admin_client, mock_db, notified):
        self._setup(mock_db, _payment())
        response = admin_client.post(self.URL)

        assert response.status_code == 200
        assert response.json() == {"refundId": "refund-1", "amount": 1000.0}
        data = mock_db.refund.create.await_args.kwargs["data"]
        assert data["status"] == "PENDING"
        assert data["source"] == "ADMIN_MANUAL"
        mock_db.payment.update_many.assert_not_awaited()

    @pytest.mark.parametrize("status", ["PENDING", "FAILED", "CANCELLED", "REFUNDED", "REFUND_PENDING"])
    def test_only_a_paid_payment(self, admin_client, mock_db, status):
        self._setup(mock_db, _payment(status=status))
        assert admin_client.post(self.URL).status_code == 409
        mock_db.refund.create.assert_not_awaited()

    def test_nothing_left_to_refund(self, admin_client, mock_db):
        self._setup(mock_db, _payment(status="PARTIALLY_REFUNDED", amountRefunded=Decimal("1000")))
        assert admin_client.post(self.URL).status_code == 409

    def test_needs_an_admin(self, patient_client):
        assert patient_client.post(self.URL).status_code == 403


class TestPaidSessionCancelled:
    async def test_collected_cash_is_owed_back_too(self, monkeypatch):
        opened = AsyncMock()
        monkeypatch.setattr(booking, "open_refund_case", opened)
        db = MagicMock()
        db.payment.find_many = AsyncMock(return_value=[_payment(method="CASH")])
        await open_refund_cases_for_paid_session(db, "s1", "patient-1")
        opened.assert_awaited_once()

    async def test_partly_refunded_payments_are_included(self):
        db = MagicMock()
        db.payment.find_many = AsyncMock(return_value=[])
        await open_refund_cases_for_paid_session(db, "s1", "patient-1")
        where = db.payment.find_many.await_args.kwargs["where"]
        assert where["status"] == {"in": ["COMPLETED", "PARTIALLY_REFUNDED"]}


class TestApprovedDecline:
    def _session(self, status):
        return MagicMock(status=status)

    @pytest.mark.parametrize(
        "status,action,follows_up",
        [
            ("DECLINE_REQUESTED", "approve", True),
            ("DECLINE_REQUESTED", "decline", False),
            ("RESCHEDULE_REQUESTED", "decline", False),
        ],
    )
    async def test_only_a_cancellation_follows_up(self, monkeypatch, status, action, follows_up):
        follow_up = AsyncMock(return_value=[])
        monkeypatch.setattr("app.services.session_lifecycle.after_status_change", follow_up)
        monkeypatch.setattr("app.services.session._enrich_session", lambda row: row)
        db = MagicMock()
        db.session.find_unique = AsyncMock(return_value=self._session(status))
        db.session.update = AsyncMock(return_value=self._session("X"))

        _, error = await resolve_session_request(db, "s1", action)

        assert error is None
        assert follow_up.await_count == (1 if follows_up else 0)


class TestTherapyDetails:
    async def test_a_session_payment_names_therapist_and_visit(self):
        db = MagicMock()
        db.session.find_many = AsyncMock(
            return_value=[
                NS(id="s1", therapistId="t1", date=NOW, time="10:00", type="HOME_VISIT",
                   therapist=NS(name="Dr. A", specialty="Neuro"))
            ]
        )
        details = await therapy_details(db, [_payment()])
        assert details["pay-1"] == {
            "therapistId": "t1", "therapistName": "Dr. A", "therapistSpecialty": "Neuro",
            "sessionDate": NOW, "sessionTime": "10:00", "sessionType": "HOME_VISIT",
        }

    async def test_a_package_not_yet_scheduled_has_no_therapist(self):
        db = MagicMock()
        db.packagepurchase.find_many = AsyncMock(
            return_value=[
                NS(id="pk1", therapistId=None, therapist=None, packageName="Stroke Rehab", status="ACTIVE")
            ]
        )
        details = await therapy_details(db, [_payment(sessionId=None, packagePurchaseId="pk1")])
        assert details["pay-1"]["packageName"] == "Stroke Rehab"
        assert details["pay-1"]["packageStatus"] == "ACTIVE"
        assert details["pay-1"]["therapistName"] is None

    async def test_a_payment_for_neither_has_no_details(self):
        assert await therapy_details(MagicMock(), [_payment(sessionId=None)]) == {}

    def test_list_route_returns_the_details(self, patient_client, mock_db):
        mock_db.payment.find_many.return_value = [_payment()]
        mock_db.payment.count.return_value = 1
        mock_db.session.find_many.return_value = [
            NS(id="s1", therapistId="t1", date=NOW, time="10:00", type="CLINIC",
               therapist=NS(name="Dr. A", specialty="Neuro"))
        ]
        body = patient_client.get("/api/v1/payments").json()
        assert body["payments"][0]["therapistName"] == "Dr. A"
        assert body["payments"][0]["sessionType"] == "CLINIC"


def _visit(id, status):
    return NS(id=id, status=status)


def _purchase(visits, **over):
    data = dict(id="pk1", status="ACTIVE", sessionsTotal=4, paymentId="pay-1", sessions=visits)
    return NS(**{**data, **over})


@pytest.fixture
def package_db(monkeypatch):
    monkeypatch.setattr("app.services.notification_events.notify_session_cancelled", AsyncMock())
    monkeypatch.setattr("app.services.session_lifecycle.after_status_change", AsyncMock())
    opened = AsyncMock(return_value=NS(id="refund-1", amount=Decimal("500")))
    monkeypatch.setattr(booking, "open_refund_case", opened)
    db = MagicMock()
    db.packagepurchase.update_many = AsyncMock(return_value=1)
    db.session.update_many = AsyncMock(return_value=1)
    db.payment.find_unique = AsyncMock(
        return_value=_payment(sessionId=None, packagePurchaseId="pk1")
    )
    db.opened = opened
    return db


class TestCancelPackage:
    async def test_refunds_only_the_visits_not_completed(self, package_db):
        visits = [
            _visit("v1", "COMPLETED"), _visit("v2", "COMPLETED"),
            _visit("v3", "SCHEDULED"), _visit("v4", "CANCELLED"),
        ]
        result = await pp.cancel_package(package_db, _purchase(visits), actor_id="admin-1")

        assert package_db.opened.await_args.kwargs["amount"] == Decimal("500.00")
        assert result["visitsCancelled"] == 1
        assert result["visitsCompleted"] == 2
        assert result["refundId"] == "refund-1"
        assert result["status"] == "CANCELLED"

    def test_money_already_returned_comes_off_the_share(self):
        payment = _payment(amountRefunded=Decimal("200"))
        assert pp.unused_share(_purchase([]), payment, 2) == Decimal("300.00")

    @pytest.mark.parametrize("status", ["CART", "PENDING_PAYMENT", "COMPLETED", "CANCELLED"])
    async def test_only_an_active_package(self, package_db, status):
        with pytest.raises(ValueError):
            await pp.cancel_package(package_db, _purchase([], status=status))
        package_db.opened.assert_not_awaited()

    async def test_refused_while_a_visit_is_running(self, package_db):
        with pytest.raises(ValueError, match="in progress"):
            await pp.cancel_package(package_db, _purchase([_visit("v1", "IN_PROGRESS")]))
        package_db.packagepurchase.update_many.assert_not_awaited()

    async def test_two_admins_cannot_both_refund(self, package_db):
        package_db.packagepurchase.update_many.return_value = 0
        with pytest.raises(ValueError):
            await pp.cancel_package(package_db, _purchase([_visit("v1", "SCHEDULED")]))
        package_db.opened.assert_not_awaited()

    async def test_uncollected_cash_is_cancelled_not_refunded(self, package_db, monkeypatch):
        package_db.payment.find_unique.return_value = _payment(status="PENDING", method="CASH")
        transition = AsyncMock(return_value=(None, True))
        monkeypatch.setattr("app.services.payments.state.transition_payment", transition)

        result = await pp.cancel_package(package_db, _purchase([_visit("v1", "SCHEDULED")]))

        assert transition.await_args.args[2] == "CANCELLED"
        package_db.opened.assert_not_awaited()
        assert result["refundId"] is None

    def test_route_needs_an_admin(self, patient_client):
        response = patient_client.post("/api/v1/packages/purchases/pk1/cancel")
        assert response.status_code == 403

    def test_route_reports_a_package_it_cannot_cancel(self, admin_client, mock_db):
        mock_db.packagepurchase.find_unique.return_value = _purchase([], status="COMPLETED")
        response = admin_client.post("/api/v1/packages/purchases/pk1/cancel")
        assert response.status_code == 409
