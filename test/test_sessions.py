from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings

from .conftest import MOCK_PATIENT, MOCK_SESSION, MOCK_THERAPIST_PROFILE

SESSION_CREATE_DATA = {
    "therapistId": "therapist-1",
    "date": "2099-07-01T10:00:00",
    "time": "10:00",
    "type": "HOME_VISIT",
    "address": "Test Address",
    "fee": 1500.0,
    "notes": None,
}


def _patient_has_visit_at_that_time(where):
    # The therapist is free; only the patient's own count finds a session.
    return 1 if "patientId" in where else 0


class TestPatientDoubleBooking:
    def test_booking_returns_409(self, patient_client, mock_db):
        mock_db.session.count.side_effect = _patient_has_visit_at_that_time

        response = patient_client.post(
            "/api/v1/sessions",
            json={**SESSION_CREATE_DATA, "therapistId": "therapist-2"},
        )

        assert response.status_code == 409
        assert "already have a visit" in response.json()["detail"]
        mock_db.session.create.assert_not_awaited()

    def test_payment_booking_returns_409(self, patient_client, mock_db):
        mock_db.familymember.find_unique.return_value = None
        mock_db.session.find_many.return_value = []
        mock_db.session.count.side_effect = _patient_has_visit_at_that_time

        response = patient_client.post(
            "/api/v1/payments/process",
            json={**SESSION_CREATE_DATA, "paymentMethod": "cash"},
        )

        assert response.status_code == 409
        assert "already have a visit" in response.json()["detail"]
        mock_db.session.create.assert_not_awaited()

    async def test_pending_hold_does_not_block_the_patient(self, mock_db):
        from app.services.session import is_patient_slot_booked

        mock_db.session.count.return_value = 0
        assert not await is_patient_slot_booked(mock_db, "p1", "2099-07-01", "10:00")
        where = mock_db.session.count.call_args.kwargs["where"]
        assert where["patientId"] == "p1"
        assert "PENDING_HOLD" not in where["status"]["in"]

    async def test_reschedule_onto_own_visit_is_refused(self, mock_db):
        from app.services.session import PATIENT_CONFLICT, _validate_slot_change

        session = SimpleNamespace(
            id="session-1",
            patientId="patient-1",
            therapistId="therapist-1",
            date=datetime(2099, 7, 1),
            time="10:00",
        )
        mock_db.session.find_first.return_value = None
        mock_db.session.count.side_effect = _patient_has_visit_at_that_time

        error = await _validate_slot_change(mock_db, session, "2099-07-02", "11:00")

        assert error == PATIENT_CONFLICT
        where = mock_db.session.count.call_args.kwargs["where"]
        assert where["id"] == {"not": "session-1"}


class TestProfileRequiredForBooking:
    @pytest.mark.parametrize(
        "change, field",
        [
            ({"phone": ""}, "phone"),
            ({"dob": None}, "dob"),
            ({"gender": "Any"}, "gender"),
            ({"city": "  "}, "city"),
        ],
    )
    def test_booking_is_refused_with_the_missing_fields(
        self, patient_client, mock_db, change, field
    ):
        from app import get_current_user
        from .conftest import _test_app

        mock_db.patientprofile.find_unique.return_value = None
        user = SimpleNamespace(**{**vars(MOCK_PATIENT), **change})
        _test_app.dependency_overrides[get_current_user] = lambda: user

        for path, body in (
            ("/api/v1/sessions", SESSION_CREATE_DATA),
            ("/api/v1/payments/process", {**SESSION_CREATE_DATA, "paymentMethod": "cash"}),
        ):
            response = patient_client.post(path, json=body)
            assert response.status_code == 400, path
            detail = response.json()["detail"]
            assert detail["code"] == "PROFILE_INCOMPLETE"
            assert detail["missingFields"] == [field]
        mock_db.session.create.assert_not_awaited()

    async def test_an_unverified_phone_can_book_while_the_check_is_off(self, mock_db):
        from app.services.patient import missing_booking_fields

        mock_db.patientprofile.find_unique.return_value = None
        user = SimpleNamespace(**{**vars(MOCK_PATIENT), "phoneVerifiedAt": None})
        with patch.object(settings, "booking_requires_verified_phone", False):
            assert await missing_booking_fields(mock_db, user) == []
        with patch.object(settings, "booking_requires_verified_phone", True):
            assert await missing_booking_fields(mock_db, user) == ["phoneVerified"]

    async def test_the_patient_profile_is_read_before_the_user(self, mock_db):
        from app.services.patient import missing_booking_fields

        user = SimpleNamespace(**{**vars(MOCK_PATIENT), "dob": None, "gender": None})
        mock_db.patientprofile.find_unique.return_value = SimpleNamespace(
            name="Test Patient", city="Pokhara", dob=datetime(1990, 1, 1), gender="Male"
        )
        assert await missing_booking_fields(mock_db, user) == []


class TestCreateSession:
    def test_create_by_patient(self, patient_client, mock_db):
        mock_db.session.count.return_value = 0
        mock_db.session.create.return_value = MOCK_SESSION

        response = patient_client.post("/api/v1/sessions", json=SESSION_CREATE_DATA)

        assert response.status_code == 201
        assert response.json()["id"] == "session-1"

    def test_create_conflict_returns_409(self, patient_client, mock_db):
        mock_db.session.count.return_value = 1

        response = patient_client.post("/api/v1/sessions", json=SESSION_CREATE_DATA)

        assert response.status_code == 409
        assert "booked" in response.json()["detail"].lower()
        mock_db.session.create.assert_not_awaited()

    def test_create_by_therapist_forbidden(self, therapist_client):
        response = therapist_client.post(
            "/api/v1/sessions", json=SESSION_CREATE_DATA
        )

        assert response.status_code == 403


class TestListSessions:
    def test_list_as_patient(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = [MOCK_SESSION]
        mock_db.session.count.return_value = 1

        response = patient_client.get("/api/v1/sessions")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert body["sessions"][0]["id"] == "session-1"

    def test_list_as_therapist(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_many.return_value = [MOCK_SESSION]
        mock_db.session.count.return_value = 1

        response = therapist_client.get("/api/v1/sessions")

        assert response.status_code == 200
        assert response.json()["total"] == 1

    def test_lists_carry_outside_service_area_defaulting_to_false(
        self, patient_client, therapist_client, mock_db
    ):
        flagged = SimpleNamespace(**{**vars(MOCK_SESSION), "outsideServiceArea": True})
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.count.return_value = 2

        mock_db.session.find_many.return_value = [flagged, MOCK_SESSION]
        for client in (patient_client, therapist_client):
            rows = client.get("/api/v1/sessions").json()["sessions"]
            assert [r["outsideServiceArea"] for r in rows] == [True, False]

    def test_therapist_list_without_a_range_is_unfiltered(
        self, therapist_client, mock_db
    ):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_many.return_value = [MOCK_SESSION]
        mock_db.session.count.return_value = 1

        response = therapist_client.get("/api/v1/sessions")

        assert response.status_code == 200
        kwargs = mock_db.session.find_many.call_args.kwargs
        assert kwargs["where"] == {
            "therapistId": MOCK_THERAPIST_PROFILE.id,
            "status": {"not": "PENDING_HOLD"},
        }
        assert (kwargs["skip"], kwargs["take"]) == (0, 100)

    def test_therapist_list_filters_by_start_and_end_date(
        self, therapist_client, mock_db
    ):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_many.return_value = [MOCK_SESSION]
        mock_db.session.count.return_value = 1

        response = therapist_client.get(
            "/api/v1/sessions?startDate=2026-11-09&endDate=2026-11-15&limit=50"
        )

        assert response.status_code == 200
        assert response.json()["total"] == 1
        kwargs = mock_db.session.find_many.call_args.kwargs
        assert kwargs["where"]["date"] == {
            "gte": datetime(2026, 11, 9),
            "lt": datetime(2026, 11, 16),
        }
        assert kwargs["take"] == 50
        # the total counts the same filtered set
        assert mock_db.session.count.call_args.kwargs["where"] == kwargs["where"]

    def test_start_date_alone_is_open_ended(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_many.return_value = []
        mock_db.session.count.return_value = 0

        response = therapist_client.get("/api/v1/sessions?startDate=2026-11-09")

        assert response.status_code == 200
        where = mock_db.session.find_many.call_args.kwargs["where"]
        assert where["date"] == {"gte": datetime(2026, 11, 9)}

    def test_patient_list_filters_by_date_too(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = []
        mock_db.session.count.return_value = 0

        response = patient_client.get("/api/v1/sessions?endDate=2026-11-09")

        assert response.status_code == 200
        where = mock_db.session.find_many.call_args.kwargs["where"]
        assert where["date"] == {"lt": datetime(2026, 11, 10)}
        assert where["patientId"] == MOCK_PATIENT.id

    @pytest.mark.parametrize(
        "query", ["startDate=tomorrow", "endDate=2026-13-01", "startDate=09/11/2026"]
    )
    def test_a_bad_date_is_rejected(self, therapist_client, mock_db, query):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE

        response = therapist_client.get(f"/api/v1/sessions?{query}")

        assert response.status_code == 422
        mock_db.session.find_many.assert_not_awaited()

    def test_a_reversed_range_is_rejected(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE

        response = therapist_client.get(
            "/api/v1/sessions?startDate=2026-11-15&endDate=2026-11-09"
        )

        assert response.status_code == 400
        mock_db.session.find_many.assert_not_awaited()

    def test_therapist_list_is_ordered_by_date_then_time(
        self, therapist_client, mock_db
    ):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_many.return_value = [MOCK_SESSION]
        mock_db.session.count.return_value = 1

        response = therapist_client.get("/api/v1/sessions")

        assert response.status_code == 200
        order = mock_db.session.find_many.call_args.kwargs["order"]
        assert order == [{"date": "asc"}, {"time": "asc"}]

    def test_list_as_therapist_no_profile(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = None

        response = therapist_client.get("/api/v1/sessions")

        assert response.status_code == 404

    def test_list_as_admin(self, admin_client, mock_db):
        mock_db.session.find_many.return_value = [MOCK_SESSION]
        mock_db.session.count.return_value = 1

        response = admin_client.get("/api/v1/sessions")

        assert response.status_code == 200
        assert response.json()["total"] == 1

    def test_admin_list_without_filters_is_newest_booking_first(
        self, admin_client, mock_db
    ):
        mock_db.session.find_many.return_value = []
        mock_db.session.count.return_value = 0

        admin_client.get("/api/v1/sessions")

        kwargs = mock_db.session.find_many.call_args.kwargs
        assert kwargs["where"] == {"status": {"not": "PENDING_HOLD"}}
        assert kwargs["order"] == {"createdAt": "desc"}

    def test_admin_list_filters_by_therapist_and_dates(self, admin_client, mock_db):
        # SCRUM-143: the admin's Therapist schedules page asks for one
        # therapist's week. The API used to ignore all three filters and
        # return the newest 100 bookings of everyone, so a booking moved to
        # 27 Nov was missing whenever it was not among those.
        mock_db.session.find_many.return_value = [MOCK_SESSION]
        mock_db.session.count.return_value = 1

        response = admin_client.get(
            "/api/v1/sessions"
            "?therapistId=therapist-1&startDate=2026-11-23&endDate=2026-11-29"
        )

        assert response.status_code == 200
        kwargs = mock_db.session.find_many.call_args.kwargs
        assert kwargs["where"] == {
            "therapistId": "therapist-1",
            "status": {"not": "PENDING_HOLD"},
            "date": {"gte": datetime(2026, 11, 23), "lt": datetime(2026, 11, 30)},
        }
        assert kwargs["order"] == [{"date": "asc"}, {"time": "asc"}]
        assert mock_db.session.count.call_args.kwargs["where"] == kwargs["where"]

    def test_therapist_id_does_not_widen_a_therapists_own_list(
        self, therapist_client, mock_db
    ):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_many.return_value = []
        mock_db.session.count.return_value = 0

        therapist_client.get("/api/v1/sessions?therapistId=someone-else")

        where = mock_db.session.find_many.call_args.kwargs["where"]
        assert where["therapistId"] == MOCK_THERAPIST_PROFILE.id


class TestGetSession:
    def test_get_by_id(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = MOCK_SESSION

        response = patient_client.get("/api/v1/sessions/session-1")

        assert response.status_code == 200
        assert response.json()["id"] == "session-1"
        assert response.json()["outsideServiceArea"] is False

    def test_get_by_id_carries_the_outside_service_area_flag(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = SimpleNamespace(
            **{**vars(MOCK_SESSION), "outsideServiceArea": True}
        )

        response = patient_client.get("/api/v1/sessions/session-1")

        assert response.status_code == 200
        assert response.json()["outsideServiceArea"] is True

    def test_get_not_found(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = None

        response = patient_client.get("/api/v1/sessions/unknown")

        assert response.status_code == 404


def _upcoming():
    """MOCK_SESSION as a live booking: its own date is in 2024, which the real
    clock now reads as a visit long past with no response (SCRUM-126)."""
    return SimpleNamespace(**{**vars(MOCK_SESSION), "date": datetime(2099, 7, 1)})


class TestUpdateSession:
    def test_update_by_patient(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = _upcoming()
        mock_db.session.update.return_value = MOCK_SESSION

        response = patient_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )

        assert response.status_code == 200

    def test_update_by_admin(self, admin_client, mock_db):
        mock_db.session.find_unique.return_value = MOCK_SESSION
        mock_db.session.update.return_value = MOCK_SESSION

        response = admin_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )

        assert response.status_code == 200

    def test_update_by_non_owner_forbidden(self, therapist_client, mock_db):
        mock_db.session.find_unique.return_value = MOCK_SESSION

        response = therapist_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )

        assert response.status_code == 403

    def test_update_not_found(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = None

        response = patient_client.put(
            "/api/v1/sessions/unknown", json={"status": "CANCELLED"}
        )

        assert response.status_code == 404

    def test_reschedule_request_admin_feed_names_the_two_people(
        self, patient_client, mock_db
    ):
        """The admin feed must say who, not "Unknown".

        `get_or_404` loads the session without relations, so enriching *that*
        row yields empty names and the feed read
        "Reschedule requested for Unknown's session with Unknown". The row
        `update_session` returns has the relations included; its names are the
        ones that must reach the admin notification.
        """
        # The lookup carries no relations (the bug's trigger) ...
        mock_db.session.find_unique.return_value = _upcoming()
        # ... but the update returns the fully-enriched row.
        fields = vars(MOCK_SESSION).copy()
        fields.update(
            status="RESCHEDULE_REQUESTED",
            therapist=MOCK_THERAPIST_PROFILE,
            patient=MOCK_PATIENT,
        )
        mock_db.session.update.return_value = SimpleNamespace(**fields)

        response = patient_client.put(
            "/api/v1/sessions/session-1", json={"status": "RESCHEDULE_REQUESTED"}
        )

        assert response.status_code == 200
        message = mock_db.adminnotification.create.await_args.kwargs["data"]["message"]
        assert "Test Patient" in message
        assert "Dr. Therapist" in message
        assert "Unknown" not in message


def _pending_session(status="RESCHEDULE_REQUESTED", notes="Need to move|"):
    fields = vars(MOCK_SESSION).copy()
    fields.update(
        status=status,
        notes=notes,
        date=datetime(2099, 7, 1),
        therapist=MOCK_THERAPIST_PROFILE,
        patient=MOCK_PATIENT,
    )
    return SimpleNamespace(**fields)


def _confirmed_session():
    fields = vars(MOCK_SESSION).copy()
    fields.update(
        status="SCHEDULED",
        date=datetime(2099, 7, 2),
        time="11:00",
        therapist=MOCK_THERAPIST_PROFILE,
        patient=MOCK_PATIENT,
    )
    return SimpleNamespace(**fields)


class TestPendingRequests:
    def test_lists_both_request_types_with_names(self, admin_client, mock_db):
        mock_db.session.find_many.return_value = [
            _pending_session("RESCHEDULE_REQUESTED"),
            _pending_session("DECLINE_REQUESTED", notes="Cannot make it|"),
        ]

        response = admin_client.get("/api/v1/admin/sessions/pending-requests")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 2
        assert body["items"][0]["patient"] == "Test Patient"
        assert body["items"][0]["therapist"] == "Dr. Therapist"
        assert body["items"][0]["requestType"] == "RESCHEDULE_REQUESTED"
        assert body["items"][0]["reason"] == "Need to move"
        assert body["items"][1]["reason"] == "Cannot make it"

    def test_non_admin_forbidden(self, patient_client, mock_db):
        response = patient_client.get("/api/v1/admin/sessions/pending-requests")
        assert response.status_code == 403


class TestResolveRequest:
    def _setup(self, mock_db, session):
        mock_db.session.find_unique.return_value = session
        mock_db.session.find_first.return_value = None
        mock_db.setting.find_unique.return_value = None
        mock_db.session.update.return_value = _confirmed_session()

    def test_approve_reschedule_moves_the_slot(self, admin_client, mock_db):
        self._setup(mock_db, _pending_session("RESCHEDULE_REQUESTED"))

        response = admin_client.post(
            "/api/v1/admin/sessions/session-1/resolve-request",
            json={"action": "approve", "newDate": "2099-07-02", "newTime": "11:00"},
        )

        assert response.status_code == 200
        data = mock_db.session.update.await_args.kwargs["data"]
        assert data["status"] == "SCHEDULED"
        assert data["time"] == "11:00"

    def test_decline_reschedule_keeps_original_time(self, admin_client, mock_db):
        self._setup(mock_db, _pending_session("RESCHEDULE_REQUESTED"))

        response = admin_client.post(
            "/api/v1/admin/sessions/session-1/resolve-request",
            json={"action": "decline"},
        )

        assert response.status_code == 200
        data = mock_db.session.update.await_args.kwargs["data"]
        assert data == {"status": "SCHEDULED"}

    def test_approve_decline_request_cancels(self, admin_client, mock_db):
        self._setup(mock_db, _pending_session("DECLINE_REQUESTED"))

        response = admin_client.post(
            "/api/v1/admin/sessions/session-1/resolve-request",
            json={"action": "approve"},
        )

        assert response.status_code == 200
        assert mock_db.session.update.await_args.kwargs["data"] == {"status": "CANCELLED"}

    def test_approve_reschedule_requires_a_new_slot(self, admin_client, mock_db):
        self._setup(mock_db, _pending_session("RESCHEDULE_REQUESTED"))

        response = admin_client.post(
            "/api/v1/admin/sessions/session-1/resolve-request",
            json={"action": "approve"},
        )

        assert response.status_code == 400
        mock_db.session.update.assert_not_awaited()

    def test_conflicting_slot_returns_409(self, admin_client, mock_db):
        self._setup(mock_db, _pending_session("RESCHEDULE_REQUESTED"))
        mock_db.session.find_first.return_value = _confirmed_session()

        response = admin_client.post(
            "/api/v1/admin/sessions/session-1/resolve-request",
            json={"action": "approve", "newDate": "2099-07-02", "newTime": "11:00"},
        )

        assert response.status_code == 409
        mock_db.session.update.assert_not_awaited()

    def test_no_pending_request_returns_400(self, admin_client, mock_db):
        self._setup(mock_db, _confirmed_session())

        response = admin_client.post(
            "/api/v1/admin/sessions/session-1/resolve-request",
            json={"action": "approve"},
        )

        assert response.status_code == 400

    def test_bad_action_returns_400(self, admin_client, mock_db):
        self._setup(mock_db, _pending_session("RESCHEDULE_REQUESTED"))

        response = admin_client.post(
            "/api/v1/admin/sessions/session-1/resolve-request",
            json={"action": "maybe"},
        )

        assert response.status_code == 400

    def test_non_admin_forbidden(self, patient_client, mock_db):
        response = patient_client.post(
            "/api/v1/admin/sessions/session-1/resolve-request",
            json={"action": "approve"},
        )

        assert response.status_code == 403


class TestDeleteSession:
    def test_delete_by_patient(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = _upcoming()

        response = patient_client.delete("/api/v1/sessions/session-1")

        assert response.status_code == 204

    def test_delete_by_admin(self, admin_client, mock_db):
        mock_db.session.find_unique.return_value = MOCK_SESSION

        response = admin_client.delete("/api/v1/sessions/session-1")

        assert response.status_code == 204

    def test_delete_by_non_owner_forbidden(self, therapist_client, mock_db):
        mock_db.session.find_unique.return_value = MOCK_SESSION

        response = therapist_client.delete("/api/v1/sessions/session-1")

        assert response.status_code == 403

    def test_delete_not_found(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = None

        response = patient_client.delete("/api/v1/sessions/unknown")

        assert response.status_code == 404


class TestBookingSurvivesSweepFailure:
    """A booking must not die because its housekeeping did.

    `expire_stale_pending_holds` runs opportunistically at the top of
    `POST /payments/process` to tidy abandoned gateway holds. It is not part of
    what the patient asked for. Before this, any failure inside it -- a client
    generated before the PENDING_HOLD migration rejects the enum outright --
    surfaced as 500 "A database error occurred" on every single booking, while
    the booking code itself was fine.
    """

    async def test_sweep_failure_is_swallowed(self, mock_db):
        from app.services.session import expire_stale_pending_holds

        mock_db.session.update_many = AsyncMock(
            side_effect=Exception("`PENDING_HOLD` is not a valid `SessionStatus`")
        )
        # Must not raise.
        await expire_stale_pending_holds(mock_db)
        mock_db.session.update_many.assert_awaited()

    async def test_sweep_still_runs_when_healthy(self, mock_db):
        from app.services.session import expire_stale_pending_holds

        mock_db.session.update_many = AsyncMock(return_value=None)
        await expire_stale_pending_holds(mock_db)
        args = mock_db.session.update_many.await_args
        assert args.kwargs["where"]["status"] == "PENDING_HOLD"
        assert args.kwargs["data"]["status"] == "CANCELLED"


class TestASlotSurvivesItsDeadSessions:
    """Cancelling a session must not take its slot with it.

    `is_slot_booked` treats a slot as taken only while an active session holds
    it, but the database carried a plain UNIQUE over
    (therapistId, date, time) regardless of status. The database won: cancel a
    session and the INSERT for the next booking hit the constraint, so the
    slot was unbookable forever and the patient got a 500. Verified against a
    live server before the fix — cancel, rebook, 500.

    PENDING_HOLD turned that from rare into routine. Every abandoned gateway
    checkout is swept to CANCELLED, so shipping the gateway on the old index
    would have destroyed one slot per abandoned payment, permanently.

    The index is partial now (`Session_therapistId_date_time_active_key`) and
    `create_session` converts a violation into the conflict it always was.
    """

    async def test_a_unique_violation_is_a_conflict_not_a_crash(self, mock_db):
        from prisma.errors import UniqueViolationError

        from app.services.session import create_session

        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            id="therapist-1", listingType="BOOKABLE"
        )
        # The service's own check says the slot is free...
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        # ...and the INSERT disagrees, which is the race the index exists for.
        mock_db.session.create.side_effect = UniqueViolationError(
            {"error": "Unique constraint failed"}
        )

        with pytest.raises(ValueError) as excinfo:
            await create_session(
                mock_db,
                {
                    "therapistId": "therapist-1",
                    "patientId": "patient-1",
                    # In the future: a past time is refused before the insert.
                    "date": datetime(2099, 7, 1),
                    "time": "10:00",
                    "address": "Test Address",
                    "fee": 1500.0,
                },
            )

        assert str(excinfo.value) == "CONFLICT", (
            "the router turns CONFLICT into a 409; anything else reaches the "
            "patient as a 500"
        )


class TestRescheduleCutoff:
    """A patient can't move a visit that starts in under 2 hours (SCRUM-105)."""

    CURRENT = datetime(2099, 7, 1)  # slot: 2099-07-01 10:00
    NEW_SLOT = {"newDate": "2099-07-02", "newTime": "11:00"}

    def _freeze(self, monkeypatch, *now):
        monkeypatch.setattr(
            "app.services.session.nepal_now", lambda: datetime(*now)
        )

    def _setup(self, mock_db, session=None):
        mock_db.session.find_unique.return_value = session or _pending_session(
            "SCHEDULED", notes=None
        )
        mock_db.session.find_first.return_value = None
        mock_db.setting.find_unique.return_value = None
        mock_db.session.update.return_value = _confirmed_session()

    def _patch(self, patient_client):
        return patient_client.patch(
            "/api/v1/sessions/session-1/reschedule", json=self.NEW_SLOT
        )

    @pytest.mark.parametrize(
        "now",
        [
            (2099, 7, 1, 8, 1),  # 1h59m before
            (2099, 7, 1, 9, 59),
            (2099, 7, 1, 10, 0),  # starting now
            (2099, 7, 1, 10, 30),  # already started
            (2099, 7, 1, 23, 0),  # long over, same day
        ],
    )
    def test_inside_two_hours_is_rejected(
        self, patient_client, mock_db, monkeypatch, now
    ):
        self._setup(mock_db)
        self._freeze(monkeypatch, *now)

        response = self._patch(patient_client)

        assert response.status_code == 400
        assert response.json()["detail"] == (
            "You cannot reschedule an appointment within 2 hours of its "
            "scheduled time. Please contact support for assistance."
        )
        mock_db.session.update.assert_not_awaited()

    @pytest.mark.parametrize(
        "now",
        [
            (2099, 7, 1, 8, 0),  # exactly 2h
            (2099, 7, 1, 7, 59),  # 2h01m
            (2099, 6, 30, 10, 0),  # the day before
        ],
    )
    def test_two_hours_or_more_is_allowed(
        self, patient_client, mock_db, monkeypatch, now
    ):
        self._setup(mock_db)
        self._freeze(monkeypatch, *now)

        response = self._patch(patient_client)

        assert response.status_code == 200
        data = mock_db.session.update.await_args.kwargs["data"]
        assert data["time"] == "11:00"

    def test_admin_approving_a_therapist_request_is_not_held_to_it(
        self, admin_client, mock_db, monkeypatch
    ):
        self._setup(mock_db, _pending_session("RESCHEDULE_REQUESTED"))
        self._freeze(monkeypatch, 2099, 7, 1, 9, 30)  # 30 min before the slot

        response = admin_client.post(
            "/api/v1/admin/sessions/session-1/resolve-request",
            json={"action": "approve", **self.NEW_SLOT},
        )

        assert response.status_code == 200
        assert mock_db.session.update.await_args.kwargs["data"]["time"] == "11:00"

    def test_a_patient_can_still_ask_for_a_reschedule_late(
        self, patient_client, mock_db, monkeypatch
    ):
        # Cutoff is on the self-service move only; the request-to-therapist
        # status change (PUT) is untouched.
        self._setup(mock_db)
        mock_db.session.update.return_value = _pending_session("RESCHEDULE_REQUESTED")
        self._freeze(monkeypatch, 2099, 7, 1, 9, 30)

        response = patient_client.put(
            "/api/v1/sessions/session-1", json={"status": "RESCHEDULE_REQUESTED"}
        )

        assert response.status_code == 200


class TestNoResponse:
    """A visit still SCHEDULED an hour after its start has had no answer from
    the therapist (SCRUM-126): derived flag on every response, and the patient
    can no longer cancel or move it themselves."""

    SLOT = datetime(2099, 7, 1)  # slot: 2099-07-01 10:00
    MESSAGE = (
        "This appointment has passed with no response from your therapist, so "
        "it cannot be cancelled. Please contact support."
    )
    #: Past the one-hour grace / still inside it.
    AFTER_GRACE = (2099, 7, 1, 11, 1)
    INSIDE_GRACE = (2099, 7, 1, 10, 30)

    def _freeze(self, monkeypatch, *now):
        for target in ("app.clock.nepal_now", "app.services.session.nepal_now"):
            monkeypatch.setattr(target, lambda: datetime(*now))

    def _row(self, status="SCHEDULED", **over):
        return SimpleNamespace(
            **{
                **vars(MOCK_SESSION),
                "status": status,
                "date": self.SLOT,
                "therapist": MOCK_THERAPIST_PROFILE,
                "patient": MOCK_PATIENT,
                **over,
            }
        )

    # -- the rule -------------------------------------------------------------

    @pytest.mark.parametrize(
        "now,expected",
        [
            ((2099, 7, 1, 9, 0), False),  # before the slot
            ((2099, 7, 1, 10, 0), False),  # exactly at start
            ((2099, 7, 1, 10, 59), False),  # start + 59 min
            ((2099, 7, 1, 11, 0), False),  # start + 60 min
            ((2099, 7, 1, 11, 1), True),  # start + 61 min
            ((2099, 7, 2, 10, 0), True),  # a day later
        ],
    )
    def test_the_grace_is_sixty_minutes_from_the_start(self, now, expected):
        from app.clock import is_no_response

        assert is_no_response(self._row(), datetime(*now)) is expected

    @pytest.mark.parametrize(
        "status",
        [
            "IN_PROGRESS",
            "COMPLETED",
            "CANCELLED",
            "PENDING_HOLD",
            "RESCHEDULE_REQUESTED",
            "DECLINE_REQUESTED",
        ],
    )
    def test_only_a_scheduled_visit_can_be_no_response(self, status):
        from app.clock import is_no_response

        assert is_no_response(self._row(status), datetime(2099, 7, 3)) is False

    def test_it_reads_a_dict_a_string_date_and_a_bad_slot(self):
        from app.clock import is_no_response

        late = datetime(2099, 7, 2)
        assert is_no_response({"status": "SCHEDULED", "date": self.SLOT, "time": "10:00"}, late)
        assert is_no_response({"status": "SCHEDULED", "date": "2099-07-01", "time": "10:00"}, late)
        assert not is_no_response({"status": "SCHEDULED", "date": self.SLOT, "time": "soon"}, late)
        assert not is_no_response({"status": "SCHEDULED", "date": None, "time": "10:00"}, late)

    def test_it_follows_nepal_time_not_the_servers(self, monkeypatch):
        from datetime import timezone

        from app.clock import NEPAL, is_no_response
        import app.clock as clock

        class FakeDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                # 04:50 UTC is 10:35 in Kathmandu on the slot day: inside grace.
                return datetime(2099, 7, 1, 4, 50, tzinfo=timezone.utc).astimezone(tz)

        monkeypatch.setattr(clock, "datetime", FakeDateTime)
        assert is_no_response(self._row()) is False
        assert NEPAL.utcoffset(None).total_seconds() == 5 * 3600 + 45 * 60

    # -- the flag on every response ----------------------------------------------

    def test_detail_carries_the_flag(self, patient_client, mock_db, monkeypatch):
        mock_db.session.find_unique.return_value = self._row()
        self._freeze(monkeypatch, *self.AFTER_GRACE)
        assert patient_client.get("/api/v1/sessions/session-1").json()["noResponse"] is True

        mock_db.session.find_unique.return_value = self._row()
        self._freeze(monkeypatch, *self.INSIDE_GRACE)
        assert patient_client.get("/api/v1/sessions/session-1").json()["noResponse"] is False

    def test_status_is_left_as_it_was(self, patient_client, mock_db, monkeypatch):
        mock_db.session.find_unique.return_value = self._row()
        self._freeze(monkeypatch, *self.AFTER_GRACE)
        body = patient_client.get("/api/v1/sessions/session-1").json()
        assert body["status"] == "SCHEDULED" and body["noResponse"] is True

    def test_every_list_carries_the_flag(
        self, patient_client, therapist_client, admin_client, mock_db, monkeypatch
    ):
        self._freeze(monkeypatch, *self.AFTER_GRACE)
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.count.return_value = 2
        for client in (patient_client, therapist_client, admin_client):
            mock_db.session.find_many.return_value = [
                self._row(),
                self._row("COMPLETED", id="session-2"),
            ]
            rows = client.get("/api/v1/sessions").json()["sessions"]
            assert [r["noResponse"] for r in rows] == [True, False]

    def test_the_created_booking_carries_it_false(self, patient_client, mock_db, monkeypatch):
        self._freeze(monkeypatch, 2099, 6, 1)
        mock_db.session.count.return_value = 0
        mock_db.session.create.return_value = self._row()
        response = patient_client.post("/api/v1/sessions", json=SESSION_CREATE_DATA)
        assert response.status_code == 201, response.text
        assert response.json()["noResponse"] is False

    def test_the_payment_response_carries_it(self, patient_client, mock_db, monkeypatch):
        from .test_cash_on_visit import BOOKING, _payment

        self._freeze(monkeypatch, 2099, 6, 1)
        mock_db.familymember.find_unique.return_value = None
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        mock_db.session.create.return_value = self._row()
        mock_db.payment.create.side_effect = lambda data: _payment(
            status=data["status"], method=data["method"]
        )
        mock_db.payment.find_unique.return_value = _payment()
        response = patient_client.post(
            "/api/v1/payments/process", json={**BOOKING, "paymentMethod": "CASH"}
        )
        assert response.status_code in (200, 201), response.text
        assert response.json()["session"]["noResponse"] is False

    def test_the_payment_session_model_carries_it(self, monkeypatch):
        from app.models.payment import SessionPaymentResponse
        from app.services.session import _enrich_session

        self._freeze(monkeypatch, *self.AFTER_GRACE)
        model = SessionPaymentResponse.model_validate(_enrich_session(self._row()))
        assert model.noResponse is True
        self._freeze(monkeypatch, *self.INSIDE_GRACE)
        model = SessionPaymentResponse.model_validate(_enrich_session(self._row()))
        assert model.noResponse is False

    def test_admin_bookings_carry_it(self, admin_client, mock_db, monkeypatch):
        self._freeze(monkeypatch, *self.AFTER_GRACE)
        keys = ("id", "patientId", "therapistId", "date", "time", "type", "status",
                "address", "fee", "notes", "createdAt", "updatedAt")
        mock_db.session.find_many.return_value = [
            SimpleNamespace(
                **{
                    **{k: getattr(self._row(), k) for k in keys},
                    "patient": SimpleNamespace(id="patient-1", name="John", phone="9800000001"),
                    "therapist": SimpleNamespace(
                        id="therapist-1",
                        name="Dr. Jane",
                        user=SimpleNamespace(name="Dr. Jane", phone="9800000002"),
                    ),
                }
            )
        ]
        mock_db.session.count.return_value = 1

        item = admin_client.get("/api/v1/admin/bookings").json()["items"][0]

        assert item["noResponse"] is True
        assert item["status"] != ""  # the status is not rewritten

    def test_the_therapists_today_list_carries_it(
        self, therapist_client, mock_db, monkeypatch
    ):
        self._freeze(monkeypatch, *self.AFTER_GRACE)
        mock_db.user.find_unique.return_value = SimpleNamespace(
            id="therapist-user-1", name="Dr. T", referralCode="SAHA-1"
        )
        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            id="therapist-1", name="Dr. T", specialty="Sports", experience=5,
            rating=4.5, reviews=2,
        )
        mock_db.session.count.return_value = 0
        today = datetime(2099, 7, 1, 9, 0)

        async def sessions(**kwargs):
            where = kwargs.get("where", {})
            if "date" in where and "status" in where:
                return [
                    SimpleNamespace(
                        id="s1", time="10:00", patientId="patient-1",
                        patient=SimpleNamespace(name="Asha Rai"), address="Lalitpur",
                        type="HOME_VISIT", status="SCHEDULED", date=today, fee=1500.0,
                    ),
                    SimpleNamespace(
                        id="s2", time="12:00", patientId="patient-1",
                        patient=SimpleNamespace(name="Asha Rai"), address="Lalitpur",
                        type="HOME_VISIT", status="SCHEDULED", date=today, fee=1500.0,
                    ),
                ]
            return []

        mock_db.session.find_many.side_effect = sessions
        mock_db.report.find_many.return_value = []
        mock_db.patientprofile.find_many.return_value = []
        mock_db.review.find_many.return_value = []

        rows = therapist_client.get("/api/v1/therapists/me/dashboard").json()["todaySessions"]

        assert [r["noResponse"] for r in rows] == [True, False]  # 10:00 is over, 12:00 is not

    # -- the patient can no longer cancel or move it ------------------------------

    def _therapist_put(self, therapist_client, payload):
        from unittest.mock import AsyncMock, patch

        with patch(
            "app.routers.sessions.get_therapist_by_user",
            new=AsyncMock(return_value=MOCK_THERAPIST_PROFILE),
        ):
            return therapist_client.put("/api/v1/sessions/session-1", json=payload)

    def test_patient_cancel_is_refused_and_nothing_is_changed(
        self, patient_client, mock_db, monkeypatch
    ):
        mock_db.session.find_unique.return_value = self._row()
        self._freeze(monkeypatch, *self.AFTER_GRACE)

        response = patient_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )

        assert response.status_code == 400
        assert response.json()["detail"] == self.MESSAGE
        mock_db.session.update.assert_not_awaited()

    @pytest.mark.parametrize("status", ["RESCHEDULE_REQUESTED", "DECLINE_REQUESTED"])
    def test_nor_can_they_ask_to_move_or_drop_it(
        self, patient_client, mock_db, monkeypatch, status
    ):
        mock_db.session.find_unique.return_value = self._row()
        self._freeze(monkeypatch, *self.AFTER_GRACE)

        response = patient_client.put("/api/v1/sessions/session-1", json={"status": status})

        assert response.status_code == 400
        assert response.json()["detail"] == self.MESSAGE
        mock_db.session.update.assert_not_awaited()

    def test_patient_delete_is_refused_and_nothing_is_deleted(
        self, patient_client, mock_db, monkeypatch
    ):
        mock_db.session.find_unique.return_value = self._row()
        self._freeze(monkeypatch, *self.AFTER_GRACE)

        response = patient_client.delete("/api/v1/sessions/session-1")

        assert response.status_code == 400
        assert response.json()["detail"] == self.MESSAGE
        mock_db.session.delete.assert_not_awaited()
        mock_db.session.update.assert_not_awaited()

    def test_patient_reschedule_is_refused(self, patient_client, mock_db, monkeypatch):
        mock_db.session.find_unique.return_value = self._row()
        mock_db.session.find_first.return_value = None
        self._freeze(monkeypatch, *self.AFTER_GRACE)

        response = patient_client.patch(
            "/api/v1/sessions/session-1/reschedule",
            json={"newDate": "2099-07-05", "newTime": "11:00"},
        )

        assert response.status_code == 400
        assert response.json()["detail"] == self.MESSAGE
        mock_db.session.update.assert_not_awaited()

    def test_cancel_inside_the_grace_still_works(self, patient_client, mock_db, monkeypatch):
        mock_db.session.find_unique.return_value = self._row()
        mock_db.session.update.return_value = self._row("CANCELLED")
        self._freeze(monkeypatch, 2099, 7, 1, 11, 0)  # start + 60 min

        response = patient_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )

        assert response.status_code == 200
        mock_db.session.update.assert_awaited()

    def test_delete_inside_the_grace_still_works(self, patient_client, mock_db, monkeypatch):
        mock_db.session.find_unique.return_value = self._row()
        self._freeze(monkeypatch, *self.INSIDE_GRACE)

        assert patient_client.delete("/api/v1/sessions/session-1").status_code == 204

    def test_therapist_cancel_after_the_grace_still_works(
        self, therapist_client, mock_db, monkeypatch
    ):
        mock_db.session.find_unique.return_value = self._row()
        mock_db.session.update.return_value = self._row("CANCELLED")
        self._freeze(monkeypatch, *self.AFTER_GRACE)

        response = self._therapist_put(therapist_client, {"status": "CANCELLED"})

        assert response.status_code == 200
        mock_db.session.update.assert_awaited()

    def test_admin_cancel_and_delete_after_the_grace_still_work(
        self, admin_client, mock_db, monkeypatch
    ):
        mock_db.session.find_unique.return_value = self._row()
        mock_db.session.update.return_value = self._row("CANCELLED")
        self._freeze(monkeypatch, *self.AFTER_GRACE)

        put = admin_client.put("/api/v1/sessions/session-1", json={"status": "CANCELLED"})
        assert put.status_code == 200

        mock_db.session.find_unique.return_value = self._row()
        assert admin_client.delete("/api/v1/sessions/session-1").status_code == 204

    def test_a_visit_that_is_not_scheduled_is_not_held(
        self, patient_client, mock_db, monkeypatch
    ):
        # The therapist answered (asked to reschedule): nothing is "no response".
        mock_db.session.find_unique.return_value = self._row("RESCHEDULE_REQUESTED")
        mock_db.session.update.return_value = self._row("CANCELLED")
        self._freeze(monkeypatch, *self.AFTER_GRACE)

        response = patient_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )

        assert response.status_code == 200
