"""FIN-01: a cash-on-visit booking is not money received.

Cash stays PENDING from booking until the visit is completed; cancelling an
unpaid booking cancels the payment; and "payment received" is only ever said
about a COMPLETED payment. Admin earnings sum COMPLETED payments, so they
follow from the status.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services.cash_payments import settle_on_session_status
from app.services.notification_events import notify_payment_received

from .conftest import MOCK_PAYMENT, MOCK_SESSION, MOCK_THERAPIST_PROFILE

BOOKING = {
    "therapistId": "therapist-1",
    "date": "2099-07-01T10:00:00",
    "time": "10:00",
    "type": "HOME_VISIT",
    "address": "House 12, Baneshwor, Kathmandu",
    "fee": 1500.0,
    "platformFee": 75.0,
}


def _payment(**over):
    return SimpleNamespace(
        **{
            **vars(MOCK_PAYMENT),
            "sessionId": "session-1",
            "method": "CASH",
            "status": "PENDING",
            **over,
        }
    )


class TestBooking:
    def _book(self, patient_client, mock_db, method):
        mock_db.familymember.find_unique.return_value = None
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        mock_db.session.create.return_value = MOCK_SESSION
        mock_db.payment.create.side_effect = lambda data: _payment(
            status=data["status"], method=data["method"]
        )
        mock_db.payment.find_unique.return_value = MOCK_PAYMENT
        with patch(
            "app.routers.payments.notify_payment_received", new=AsyncMock()
        ) as notified:
            response = patient_client.post(
                "/api/v1/payments/process",
                json={**BOOKING, "paymentMethod": method},
            )
        return response, notified

    def test_cash_is_pending_and_nobody_is_told_it_was_paid(
        self, patient_client, mock_db
    ):
        response, notified = self._book(patient_client, mock_db, "CASH")

        assert response.status_code in (200, 201), response.text
        created = mock_db.payment.create.call_args.kwargs["data"]
        assert created["status"] == "PENDING"
        notified.assert_not_called()

    def test_the_booking_itself_is_still_confirmed(self, patient_client, mock_db):
        response, _ = self._book(patient_client, mock_db, "cash")
        assert response.json()["session"]["status"] == "SCHEDULED"


class TestSettling:
    async def test_completing_the_visit_collects_the_cash(self, mock_db):
        mock_db.payment.find_many.return_value = [_payment(id="p1")]

        settled = await settle_on_session_status(mock_db, "session-1", "COMPLETED")

        assert settled == ["p1"]
        call = mock_db.payment.update_many.await_args.kwargs
        # Compare-and-set: only a payment still PENDING is moved.
        assert call["where"] == {"id": "p1", "status": "PENDING"}
        assert call["data"]["status"] == "COMPLETED"

    async def test_completing_leaves_an_unpaid_gateway_payment_alone(self, mock_db):
        # Only eSewa/Khalti can say an eSewa/Khalti payment went through.
        mock_db.payment.find_many.return_value = [_payment(method="ESEWA")]

        settled = await settle_on_session_status(mock_db, "session-1", "COMPLETED")

        assert settled == []
        mock_db.payment.update_many.assert_not_awaited()

    @pytest.mark.parametrize("method", ["CASH", "ESEWA"])
    async def test_cancelling_cancels_whatever_was_unpaid(self, mock_db, method):
        mock_db.payment.find_many.return_value = [_payment(method=method)]

        settled = await settle_on_session_status(mock_db, "session-1", "CANCELLED")

        assert settled == []
        data = mock_db.payment.update_many.await_args.kwargs["data"]
        assert data == {"status": "CANCELLED"}

    async def test_only_pending_payments_are_looked_at(self, mock_db):
        mock_db.payment.find_many.return_value = []
        await settle_on_session_status(mock_db, "session-1", "CANCELLED")
        where = mock_db.payment.find_many.await_args.kwargs["where"]
        assert where == {"sessionId": "session-1", "status": "PENDING"}

    async def test_a_lookup_failure_does_not_raise(self, mock_db):
        mock_db.payment.find_many.side_effect = RuntimeError("db down")
        assert await settle_on_session_status(mock_db, "s", "COMPLETED") == []


class TestThroughTheSessionEndpoint:
    def test_ending_the_visit_settles_and_announces_the_cash(
        self, therapist_client, mock_db
    ):
        # Ending is now the only way a therapist completes a visit, so the
        # cash-on-visit settlement hangs off the timer's End call.
        started = datetime.now(timezone.utc) - timedelta(minutes=30)
        running = SimpleNamespace(
            **{**vars(MOCK_SESSION), "status": "IN_PROGRESS", "startedAt": started}
        )
        completed = SimpleNamespace(
            **{**vars(running), "status": "COMPLETED", "durationMinutes": 30}
        )
        reads = {"count": 0}

        def lookup(**_kwargs):
            reads["count"] += 1
            return running if reads["count"] == 1 else completed

        mock_db.session.find_unique.side_effect = lookup
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.update_many.return_value = SimpleNamespace(count=1)
        mock_db.payment.find_many.return_value = [_payment(id="p1")]

        with patch(
            "app.routers.sessions.notify_payment_received", new=AsyncMock()
        ) as notified, patch(
            "app.routers.sessions.get_therapist_by_user",
            new=AsyncMock(return_value=MOCK_THERAPIST_PROFILE),
        ), patch(
            # Referral payout runs on the same transition; not what is under test.
            "app.services.points.award_referral_for_session",
            new=AsyncMock(return_value=[]),
        ):
            response = therapist_client.post("/api/v1/sessions/session-1/end")

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "COMPLETED"
        assert mock_db.payment.update_many.await_args.kwargs["data"]["status"] == "COMPLETED"
        notified.assert_called_once()
        assert notified.call_args.args[1] == "p1"

    def test_cancelling_an_unpaid_booking_cancels_its_payment(
        self, patient_client, mock_db
    ):
        mock_db.session.find_unique.return_value = SimpleNamespace(
            **{**vars(MOCK_SESSION), "date": datetime(2099, 7, 1)}
        )
        mock_db.session.update.return_value = SimpleNamespace(
            **{**vars(MOCK_SESSION), "status": "CANCELLED"}
        )
        mock_db.payment.find_many.return_value = [_payment(id="p1")]

        response = patient_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )

        assert response.status_code == 200, response.text
        assert mock_db.payment.update_many.await_args.kwargs["data"] == {
            "status": "CANCELLED"
        }


class TestTheNotice:
    async def test_is_never_sent_for_a_pending_payment(self, mock_db):
        mock_db.payment.find_unique.return_value = _payment(status="PENDING")
        with patch(
            "app.services.notification_events.notify_once", new=AsyncMock()
        ) as sent:
            await notify_payment_received(mock_db, "p1")
        sent.assert_not_called()

    async def test_is_sent_once_the_money_is_in(self, mock_db):
        mock_db.payment.find_unique.return_value = _payment(
            status="COMPLETED", sessionId=None
        )
        with patch(
            "app.services.notification_events.notify_once", new=AsyncMock()
        ) as sent:
            await notify_payment_received(mock_db, "p1")
        sent.assert_called_once()
