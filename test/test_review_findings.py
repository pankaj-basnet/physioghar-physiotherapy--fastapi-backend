"""Bugs found by the sub-agent review of this branch, each pinned by a test.

The reviewer proved each of these with a throwaway probe; these keep them
fixed.
"""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services.cash_payments import settle_on_session_status
from app.services.session_lifecycle import after_status_change, refund_redeemed_points

from .conftest import MOCK_PAYMENT, MOCK_SESSION, MOCK_THERAPIST_PROFILE

BOOKING = {
    "therapistId": "therapist-1",
    "date": "2099-07-01T10:00:00",
    "time": "10:00",
    "type": "HOME_VISIT",
    "address": "House 12, Baneshwor, Kathmandu",
    "fee": 1500.0,
}


def _session(**over):
    # An upcoming visit by default: MOCK_SESSION's own 2024 date would read as
    # one that passed with no response (SCRUM-126).
    return SimpleNamespace(
        **{**vars(MOCK_SESSION), "date": datetime(2099, 7, 1), **over}
    )


class TestStatusPermissions:
    """A patient used to set COMPLETED on their own visit, which marked their
    unpaid cash as received and awarded referral points."""

    @pytest.mark.parametrize("status", ["COMPLETED", "IN_PROGRESS", "SCHEDULED"])
    def test_a_patient_cannot_close_or_confirm_their_own_visit(
        self, patient_client, mock_db, status
    ):
        mock_db.session.find_unique.return_value = _session(status="SCHEDULED")
        response = patient_client.put(
            "/api/v1/sessions/session-1", json={"status": status}
        )
        assert response.status_code == 403
        mock_db.session.update.assert_not_awaited()

    def test_a_patient_can_still_cancel(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = _session(status="SCHEDULED")
        mock_db.session.update.return_value = _session(status="CANCELLED")
        response = patient_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )
        assert response.status_code == 200

    def test_nobody_but_an_admin_takes_a_hold_out_of_waiting_for_payment(
        self, therapist_client, mock_db
    ):
        mock_db.session.find_unique.return_value = _session(status="PENDING_HOLD")
        with patch(
            "app.routers.sessions.get_therapist_by_user",
            new=AsyncMock(return_value=MOCK_THERAPIST_PROFILE),
        ):
            response = therapist_client.put(
                "/api/v1/sessions/session-1", json={"status": "SCHEDULED"}
            )
        assert response.status_code == 409

    def test_a_visit_cannot_be_started_before_its_day(
        self, therapist_client, mock_db
    ):
        """The day rule moved to Start, which is the only way to complete.

        Completion is a consequence of ending a started visit, so refusing the
        start keeps a future visit from being marked complete.
        """
        from datetime import datetime

        mock_db.session.find_unique.return_value = _session(
            status="SCHEDULED", date=datetime(2099, 1, 1)
        )
        with patch(
            "app.routers.sessions.get_therapist_by_user",
            new=AsyncMock(return_value=MOCK_THERAPIST_PROFILE),
        ):
            response = therapist_client.post("/api/v1/sessions/session-1/start")
        assert response.status_code == 400
        assert "scheduled time" in response.json()["detail"]
        mock_db.session.update_many.assert_not_awaited()

    def test_moving_a_visit_goes_through_reschedule(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = _session(status="SCHEDULED")
        response = patient_client.put(
            "/api/v1/sessions/session-1",
            json={"date": "2020-01-01T00:00:00", "time": "10:00"},
        )
        assert response.status_code == 400


class TestPastTimes:
    def test_a_gateway_booking_in_the_past_is_refused_too(self, patient_client, mock_db):
        # The past check used to be skipped whenever a status was set, which
        # is every eSewa/Khalti booking (PENDING_HOLD).
        mock_db.familymember.find_unique.return_value = None
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        response = patient_client.post(
            "/api/v1/payments/process",
            json={**BOOKING, "date": "2020-01-01T00:00:00", "paymentMethod": "esewa"},
        )
        assert response.status_code == 400
        mock_db.session.create.assert_not_awaited()

    @pytest.mark.parametrize("time", ["10:00:00", "10:00 AM", "9:00", "24:00"])
    def test_times_must_be_hh_mm(self, patient_client, mock_db, time):
        # "10:00:00" made the past check give up, and slipped past the
        # double-booking check too (an exact string match).
        response = patient_client.post(
            "/api/v1/sessions", json={**BOOKING, "time": time}
        )
        assert response.status_code == 422

    def test_a_reschedule_into_the_past_is_refused(self, patient_client, mock_db):
        from datetime import datetime

        mock_db.session.find_unique.return_value = _session(
            status="SCHEDULED", date=datetime(2099, 7, 1), therapist=MOCK_THERAPIST_PROFILE
        )
        response = patient_client.patch(
            "/api/v1/sessions/session-1/reschedule",
            json={"newDate": "2020-01-01", "newTime": "10:00"},
        )
        assert response.status_code in (400, 409)
        assert "passed" in response.text


class TestWhoSeesASession:
    def test_another_patient_cannot_read_it(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = _session(patientId="someone-else")
        mock_db.therapist.find_first.return_value = None
        with patch(
            "app.routers.sessions.get_therapist_by_user", new=AsyncMock(return_value=None)
        ):
            response = patient_client.get("/api/v1/sessions/session-1")
        assert response.status_code == 404

    def test_its_patient_can(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = _session()
        response = patient_client.get("/api/v1/sessions/session-1")
        assert response.status_code == 200

    def test_slot_calendars_hide_patient_details_from_other_users(
        self, patient_client, mock_db
    ):
        booked = {
            "date": "2099-07-01", "time": "10:00", "status": "booked",
            "patientName": "Ramesh", "patientPhone": "98", "fee": 1500, "sessionId": "s",
        }
        with patch(
            "app.routers.availability.get_therapist",
            new=AsyncMock(return_value=SimpleNamespace(id="therapist-1", userId="therapist-user-1")),
        ), patch(
            "app.routers.availability.get_slots_for_range",
            new=AsyncMock(return_value={"slots": [booked], "blocks": []}),
        ):
            response = patient_client.get(
                "/api/v1/availability/slots",
                params={"from_date": "2099-07-01", "to_date": "2099-07-01", "therapist_id": "therapist-1"},
            )
        assert response.status_code == 200
        slot = response.json()["slots"][0]
        assert slot["status"] == "booked"
        assert slot.get("patientName") is None
        assert slot.get("patientPhone") is None
        assert slot.get("sessionId") is None


class TestPayments:
    async def test_settling_touches_only_the_patients_own_payment(self, mock_db):
        mock_db.payment.find_many.return_value = []
        await settle_on_session_status(mock_db, "s1", "COMPLETED", payer_id="patient-1")
        where = mock_db.payment.find_many.await_args.kwargs["where"]
        assert where["userId"] == "patient-1"

    def test_a_payment_cannot_be_attached_to_someone_elses_session(
        self, therapist_client, mock_db
    ):
        mock_db.session.find_unique.return_value = _session(patientId="patient-1")
        response = therapist_client.post(
            "/api/v1/payments",
            json={"amount": 999999, "method": "CASH", "sessionId": "session-1"},
        )
        # Payment rows are admin-only now; nobody else can attach one anywhere.
        assert response.status_code == 403
        mock_db.payment.create.assert_not_awaited()

    def test_admin_status_edits_keep_to_real_statuses(self, admin_client, mock_db):
        mock_db.payment.find_unique.return_value = MOCK_PAYMENT
        response = admin_client.put(
            "/api/v1/admin/payments/payment-1", json={"status": "Bogus"}
        )
        assert response.status_code == 400

    def test_paid_from_the_web_is_stored_as_completed(self, admin_client, mock_db):
        mock_db.payment.find_unique.return_value = MOCK_PAYMENT
        mock_db.payment.update.return_value = SimpleNamespace(
            **{**vars(MOCK_PAYMENT), "status": "COMPLETED"}
        )
        response = admin_client.put(
            "/api/v1/admin/payments/payment-1", json={"status": "Paid"}
        )
        assert response.status_code == 200
        assert mock_db.payment.update_many.await_args.kwargs["data"]["status"] == "COMPLETED"


class TestPoints:
    def _book(self, patient_client, mock_db, points, *, balance=1000):
        mock_db.familymember.find_unique.return_value = None
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        mock_db.session.create.return_value = MOCK_SESSION
        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            id="therapist-1", price=1500.0, listingType="BOOKABLE"
        )
        mock_db.setting.find_unique.return_value = None  # defaults: 5%, 1 pt = Rs 1
        mock_db.payment.create.return_value = MOCK_PAYMENT
        mock_db.payment.find_unique.return_value = MOCK_PAYMENT
        with patch(
            "app.services.points.get_balance", new=AsyncMock(return_value={"balance": balance})
        ), patch("app.services.points.mature_pending", new=AsyncMock()), patch(
            "app.services.points._exists", new=AsyncMock(return_value=False)
        ):
            return patient_client.post(
                "/api/v1/payments/process",
                json={**BOOKING, "paymentMethod": "CASH", "pointsToUse": points},
            )

    def test_points_come_off_what_is_charged(self, patient_client, mock_db):
        response = self._book(patient_client, mock_db, 700)
        assert response.status_code in (200, 201), response.text
        data = mock_db.payment.create.call_args.kwargs["data"]
        # Rs 1,500 - 700 points + 5% of the full Rs 1,500.
        assert data["amount"] == 1500 - 700 + 75

    def test_too_many_points_undoes_the_booking(self, patient_client, mock_db):
        response = self._book(patient_client, mock_db, 900)  # cap is half: 750
        assert response.status_code == 400
        mock_db.payment.create.assert_not_awaited()
        statuses = [c.kwargs["data"].get("status") for c in mock_db.session.update.await_args_list]
        assert "CANCELLED" in statuses

    async def test_cancelling_gives_the_points_back_once(self, mock_db):
        mock_db.pointtransaction.find_many.return_value = [
            SimpleNamespace(id="tx1", userId="patient-1", delta=-300)
        ]
        with patch("app.services.points._exists", new=AsyncMock(return_value=False)):
            assert await refund_redeemed_points(mock_db, "s1") == 300
        args = mock_db.pointtransaction.create.await_args.kwargs["data"]
        assert args["delta"] == 300
        assert args["idempotencyKey"] == "redeem-refund:tx1"


class TestPaidForAGoneHold:
    def test_is_reported_as_refund_required_not_success(self, patient_client, mock_db):
        pending = SimpleNamespace(
            **{**vars(MOCK_PAYMENT), "method": "ESEWA", "status": "PENDING", "sessionId": "session-1"}
        )
        paid = SimpleNamespace(**{**vars(pending), "status": "COMPLETED"})
        mock_db.payment.find_unique.return_value = pending
        mock_db.payment.update.return_value = paid
        mock_db.session.find_unique.return_value = _session(status="CANCELLED")
        from app.services.payments.gateway import COMPLETED, GatewayVerification

        # No callback params: the owner is refreshing an interrupted checkout,
        # so confirm asks the provider through lookup(), not verify().
        fake_gateway = SimpleNamespace(
            name="esewa",
            callback_reference=lambda params: None,
            verify=AsyncMock(return_value=GatewayVerification(COMPLETED, ref="ref-1")),
            lookup=AsyncMock(return_value=GatewayVerification(COMPLETED, ref="ref-1")),
        )
        with patch("app.routers.payments.get_gateway", return_value=fake_gateway):
            response = patient_client.post(
                "/api/v1/payments/payment-1/confirm", json={"params": {}}
            )
        assert response.status_code == 200, response.text
        assert response.json()["result"] == "REFUND_REQUIRED"


class TestDelete:
    def test_a_completed_visit_cannot_be_deleted_by_its_patient(
        self, patient_client, mock_db
    ):
        mock_db.session.find_unique.return_value = _session(status="COMPLETED")
        response = patient_client.delete("/api/v1/sessions/session-1")
        assert response.status_code == 409
        mock_db.session.delete.assert_not_awaited()

    def test_deleting_cancels_the_pending_payment_first(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = _session(status="SCHEDULED")
        mock_db.payment.find_many.return_value = [
            SimpleNamespace(id="p1", method="CASH", status="PENDING")
        ]
        mock_db.pointtransaction.find_many.return_value = []
        mock_db.review.find_unique.return_value = None
        response = patient_client.delete("/api/v1/sessions/session-1")
        assert response.status_code == 204
        assert mock_db.payment.update_many.await_args.kwargs["data"] == {"status": "CANCELLED"}


class TestSlotGrids:
    async def test_a_cancelled_or_unpaid_session_does_not_hold_its_slot(self, mock_db):
        from app.services.availability import get_slots_for_range

        mock_db.therapist.find_unique.return_value = SimpleNamespace(id="t1", userId="u1")
        mock_db.availabilityslot.find_many.return_value = []
        mock_db.session.find_many.return_value = []
        mock_db.availabilityblock.find_many.return_value = []
        with patch(
            "app.services.availability._get_wh",
            new=AsyncMock(return_value={"start": "09:00", "end": "17:00", "sessionDuration": 60, "breakDuration": 0}),
        ):
            await get_slots_for_range(mock_db, "t1", "2099-07-01", "2099-07-01")
        where = mock_db.session.find_many.await_args.kwargs["where"]
        assert where["status"] == {"notIn": ["CANCELLED", "PENDING_HOLD"]}
