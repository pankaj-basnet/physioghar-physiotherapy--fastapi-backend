"""SCRUM-130: the patient confirms (or disputes) a completed visit.

Everything is mocked. A tiny store stands in for the `Session` row so the
compare-and-set writes behave like the database: a write only lands when its
`where` still matches, and a second tap sees what the first one wrote.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import session_completion
from app.services.session import _enrich_session

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_PROFILE

ENDED = datetime(2026, 11, 16, 5, 0, tzinfo=timezone.utc)
CONFIRMED_AT = datetime(2026, 11, 17, 4, 0)
DISPUTED_AT = datetime(2026, 11, 17, 3, 0)

CONFIRM = "/api/v1/sessions/session-1/confirm-completion"
DISPUTE = "/api/v1/sessions/session-1/dispute-completion"
ADMIN_COMPLETION = "/api/v1/admin/bookings/session-1/completion"

NOT_COMPLETED = "Only a completed visit can be confirmed."
DISPUTED = "A problem was already reported for this visit."


def _row(**over) -> SimpleNamespace:
    fields = {
        "id": "session-1",
        "therapistId": "therapist-1",
        "patientId": "patient-1",
        "familyMemberId": None,
        "date": datetime(2026, 11, 16),
        "time": "09:00",
        "type": "HOME_VISIT",
        "status": "COMPLETED",
        "address": "Test Address",
        "fee": 1500.0,
        "notes": None,
        "startedAt": ENDED - timedelta(minutes=50),
        "endedAt": ENDED,
        "durationMinutes": 50,
        "plannedMinutes": 60,
        "patientConfirmedAt": None,
        "completionDisputedAt": None,
        "createdAt": datetime(2026, 11, 1),
        "updatedAt": datetime(2026, 11, 16),
        "therapist": MOCK_THERAPIST_PROFILE,
        "patient": MOCK_PATIENT,
        "familyMember": None,
    }
    return SimpleNamespace(**{**fields, **over})


class Store:
    """One session row whose `update_many` honours its `where`."""

    def __init__(self, mock_db, **over):
        self.row = _row(**over)
        self.writes: list[dict] = []
        mock_db.session.find_unique.side_effect = self._find
        mock_db.session.update_many.side_effect = self._update_many
        mock_db.payment.find_many.return_value = []
        mock_db.review.find_many.return_value = []
        mock_db.review.find_first.return_value = None
        mock_db.complaint.find_first.return_value = None
        mock_db.complaint.create.side_effect = self._create_complaint
        mock_db.adminnotification.create = AsyncMock()
        mock_db.activitylog.create = AsyncMock()
        self.db = mock_db

    async def _find(self, **_kwargs):
        return self.row

    async def _update_many(self, *, where, data):
        for key, value in where.items():
            if key != "id" and getattr(self.row, key) != value:
                return 0
        self.writes.append(data)
        for key, value in data.items():
            setattr(self.row, key, value)
        return 1

    async def _create_complaint(self, *, data):
        return SimpleNamespace(id="complaint-1", **data)


@pytest.fixture
def notified(monkeypatch):
    """Replaces the therapist notification the confirm route schedules."""
    fake = AsyncMock()
    monkeypatch.setattr("app.routers.sessions.notify_session_confirmed", fake)
    return fake


# ── the three derived fields ────────────────────────────────────────────────


class TestFlags:
    @pytest.mark.parametrize(
        ("over", "confirmed", "disputed", "awaiting"),
        [
            ({}, None, False, True),
            ({"patientConfirmedAt": CONFIRMED_AT}, CONFIRMED_AT, False, False),
            ({"completionDisputedAt": DISPUTED_AT}, None, True, False),
            (
                {"patientConfirmedAt": CONFIRMED_AT, "completionDisputedAt": DISPUTED_AT},
                CONFIRMED_AT,
                True,
                False,
            ),
            ({"status": "SCHEDULED"}, None, False, False),
            ({"status": "IN_PROGRESS"}, None, False, False),
            ({"status": "CANCELLED"}, None, False, False),
        ],
    )
    def test_the_row_decides_them(self, over, confirmed, disputed, awaiting):
        d = _enrich_session(_row(**over))

        assert d["patientConfirmedAt"] == confirmed
        assert d["completionDisputed"] is disputed
        assert d["awaitingConfirmation"] is awaiting

    def test_a_legacy_row_without_the_columns_reads_as_unanswered(self):
        # Rows and mocks from before the columns existed carry no attribute at
        # all: that reads as "no answer", so a completed one is awaiting.
        legacy = _row()
        del legacy.patientConfirmedAt, legacy.completionDisputedAt

        flags = session_completion.completion_fields(legacy)

        assert flags == {
            "patientConfirmedAt": None,
            "completionDisputed": False,
            "awaitingConfirmation": True,
        }

    def test_a_bare_mock_attribute_is_not_an_answer(self):
        from unittest.mock import MagicMock

        flags = session_completion.completion_fields(MagicMock(status="COMPLETED"))

        assert flags["patientConfirmedAt"] is None
        assert flags["completionDisputed"] is False

    def test_a_dict_row_works_too(self):
        flags = session_completion.completion_fields(
            {"status": "COMPLETED", "patientConfirmedAt": CONFIRMED_AT}
        )

        assert flags["awaitingConfirmation"] is False

    def test_the_detail_carries_them(self, patient_client, mock_db):
        Store(mock_db)

        body = patient_client.get("/api/v1/sessions/session-1").json()

        assert body["patientConfirmedAt"] is None
        assert body["completionDisputed"] is False
        assert body["awaitingConfirmation"] is True

    def test_every_list_carries_them(
        self, patient_client, therapist_client, admin_client, mock_db
    ):
        Store(mock_db)
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.therapist.find_first.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.count.return_value = 2
        mock_db.report.find_many.return_value = []
        for client in (patient_client, therapist_client, admin_client):
            mock_db.session.find_many.return_value = [
                _row(),
                _row(id="session-2", patientConfirmedAt=CONFIRMED_AT),
                _row(id="session-3", completionDisputedAt=DISPUTED_AT),
                _row(id="session-4", status="SCHEDULED"),
            ]
            rows = client.get("/api/v1/sessions").json()["sessions"]
            assert [r["awaitingConfirmation"] for r in rows] == [True, False, False, False]
            assert [r["completionDisputed"] for r in rows] == [False, False, True, False]
            assert [bool(r["patientConfirmedAt"]) for r in rows] == [False, True, False, False]

    def test_the_payment_session_model_carries_them(self):
        from app.models.payment import SessionPaymentResponse

        model = SessionPaymentResponse.model_validate(
            _enrich_session(_row(completionDisputedAt=DISPUTED_AT))
        )

        assert model.completionDisputed is True
        assert model.awaitingConfirmation is False
        assert model.patientConfirmedAt is None

    def test_the_bare_models_default_to_false(self):
        from app.models.payment import SessionPaymentResponse
        from app.models.session import SessionResponse

        for model, extra in (
            (SessionResponse, {"therapistId": "t", "patientId": "p", "time": "09:00",
                               "fee": 1.0}),
            (SessionPaymentResponse, {"therapistId": "t", "patientId": "p",
                                      "time": "09:00", "fee": 1.0}),
        ):
            built = model.model_validate(
                {
                    "id": "s",
                    "date": datetime(2026, 11, 16),
                    "type": "HOME_VISIT",
                    "status": "COMPLETED",
                    "address": "a",
                    "createdAt": datetime(2026, 11, 1),
                    "updatedAt": datetime(2026, 11, 1),
                    **extra,
                }
            )
            assert built.patientConfirmedAt is None
            assert built.completionDisputed is False
            assert built.awaitingConfirmation is False

    def test_the_admin_booking_list_carries_them(self, admin_client, mock_db):
        keys = ("id", "patientId", "therapistId", "date", "time", "type", "status",
                "address", "fee", "notes", "createdAt", "updatedAt")

        def booking(**over):
            base = _row(**over)
            return SimpleNamespace(
                **{
                    **{k: getattr(base, k) for k in keys},
                    "patientConfirmedAt": base.patientConfirmedAt,
                    "completionDisputedAt": base.completionDisputedAt,
                    "patient": SimpleNamespace(id="patient-1", name="John", phone="9800000001"),
                    "therapist": SimpleNamespace(id="therapist-1", name="Dr. Jane",
                                                 userId="therapist-user-1"),
                }
            )

        mock_db.session.find_many.return_value = [
            booking(),
            booking(id="session-2", patientConfirmedAt=CONFIRMED_AT),
            booking(id="session-3", completionDisputedAt=DISPUTED_AT),
        ]
        mock_db.session.count.return_value = 3
        mock_db.user.find_unique.return_value = SimpleNamespace(name="Dr. Jane", phone="9800000002")

        items = admin_client.get("/api/v1/admin/bookings").json()["items"]

        assert [i["awaitingConfirmation"] for i in items] == [True, False, False]
        assert [i["completionDisputed"] for i in items] == [False, False, True]
        assert [bool(i["patientConfirmedAt"]) for i in items] == [False, True, False]

    def test_the_therapists_today_list_carries_them(self, therapist_client, mock_db):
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
                    )
                ]
            return []

        mock_db.session.find_many.side_effect = sessions
        mock_db.report.find_many.return_value = []
        mock_db.patientprofile.find_many.return_value = []
        mock_db.review.find_many.return_value = []

        row = therapist_client.get("/api/v1/therapists/me/dashboard").json()["todaySessions"][0]

        assert row["patientConfirmedAt"] is None
        assert row["completionDisputed"] is False
        assert row["awaitingConfirmation"] is False


# ── POST /sessions/{id}/confirm-completion ──────────────────────────────────


class TestConfirm:
    def test_a_patient_confirms_a_completed_visit(self, patient_client, mock_db, notified):
        store = Store(mock_db)

        response = patient_client.post(CONFIRM)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["id"] == "session-1"
        assert body["status"] == "COMPLETED"
        assert body["patientConfirmedAt"] is not None
        assert body["completionDisputed"] is False
        assert body["awaitingConfirmation"] is False
        assert list(store.writes[0]) == ["patientConfirmedAt"]
        assert isinstance(store.row.patientConfirmedAt, datetime)

    def test_the_write_is_a_compare_and_set_on_an_unanswered_completed_visit(
        self, patient_client, mock_db, notified
    ):
        Store(mock_db)

        patient_client.post(CONFIRM)

        assert mock_db.session.update_many.await_args.kwargs["where"] == {
            "id": "session-1",
            "status": "COMPLETED",
            "patientConfirmedAt": None,
            "completionDisputedAt": None,
        }

    def test_the_therapist_is_told_once(self, patient_client, mock_db, notified):
        Store(mock_db)

        patient_client.post(CONFIRM)

        notified.assert_awaited_once_with(mock_db, "session-1")

    def test_confirming_twice_keeps_the_first_time_and_tells_nobody_again(
        self, patient_client, mock_db, notified
    ):
        store = Store(mock_db)

        first = patient_client.post(CONFIRM)
        stamped = store.row.patientConfirmedAt
        second = patient_client.post(CONFIRM)

        assert (first.status_code, second.status_code) == (200, 200)
        assert store.row.patientConfirmedAt == stamped
        assert len(store.writes) == 1
        assert second.json()["patientConfirmedAt"] == first.json()["patientConfirmedAt"]
        notified.assert_awaited_once()

    def test_a_visit_booked_for_a_family_member_is_the_bookers_to_confirm(
        self, patient_client, mock_db, notified
    ):
        Store(mock_db, familyMemberId="member-1", careRecipientName=None)

        assert patient_client.post(CONFIRM).status_code == 200

    @pytest.mark.parametrize("status", ["SCHEDULED", "IN_PROGRESS", "CANCELLED", "PENDING_HOLD"])
    def test_only_a_completed_visit_can_be_confirmed(
        self, patient_client, mock_db, notified, status
    ):
        store = Store(mock_db, status=status)

        response = patient_client.post(CONFIRM)

        assert response.status_code == 409
        assert response.json()["detail"] == NOT_COMPLETED
        assert store.writes == []
        notified.assert_not_awaited()

    def test_an_open_dispute_blocks_it(self, patient_client, mock_db, notified):
        store = Store(mock_db, completionDisputedAt=DISPUTED_AT)

        response = patient_client.post(CONFIRM)

        assert response.status_code == 409
        assert response.json()["detail"] == DISPUTED
        assert store.writes == []
        notified.assert_not_awaited()

    def test_a_dispute_filed_between_the_read_and_the_write_wins(
        self, patient_client, mock_db, notified
    ):
        store = Store(mock_db)

        async def lose_the_race(*, where, data):
            store.row.completionDisputedAt = DISPUTED_AT
            return 0

        mock_db.session.update_many.side_effect = lose_the_race

        response = patient_client.post(CONFIRM)

        assert response.status_code == 409
        assert response.json()["detail"] == DISPUTED
        notified.assert_not_awaited()

    def test_a_confirmation_an_admin_gave_over_a_dispute_stands(
        self, patient_client, mock_db, notified
    ):
        store = Store(
            mock_db, completionDisputedAt=DISPUTED_AT, patientConfirmedAt=CONFIRMED_AT
        )

        response = patient_client.post(CONFIRM)

        assert response.status_code == 200
        body = response.json()
        assert body["completionDisputed"] is True
        assert body["awaitingConfirmation"] is False
        assert store.writes == []

    def test_someone_elses_visit_is_not_found(self, patient_client, mock_db, notified):
        store = Store(mock_db, patientId="patient-2")

        response = patient_client.post(CONFIRM)

        assert response.status_code == 404
        assert store.writes == []
        notified.assert_not_awaited()

    def test_a_missing_visit_is_not_found(self, patient_client, mock_db, notified):
        mock_db.session.find_unique.return_value = None

        assert patient_client.post(CONFIRM).status_code == 404

    @pytest.mark.parametrize("who", ["therapist_client", "admin_client"])
    def test_only_a_patient_can_confirm(self, request, mock_db, notified, who):
        client = request.getfixturevalue(who)
        store = Store(mock_db)

        response = client.post(CONFIRM)

        assert response.status_code == 403
        assert response.json()["detail"] == "Only the patient can confirm a visit."
        assert store.writes == []
        mock_db.session.find_unique.assert_not_awaited()

    def test_cash_visits_confirm_like_any_other(self, patient_client, mock_db, notified):
        store = Store(mock_db)
        mock_db.payment.find_many.return_value = [
            SimpleNamespace(sessionId="session-1", method="CASH", status="PENDING")
        ]

        response = patient_client.post(CONFIRM)

        assert response.status_code == 200
        assert response.json()["paymentMethod"] == "CASH"
        assert len(store.writes) == 1


# ── POST /sessions/{id}/dispute-completion ──────────────────────────────────


class TestDispute:
    def test_a_patient_reports_a_problem(self, patient_client, mock_db):
        store = Store(mock_db)

        response = patient_client.post(DISPUTE, json={"description": "Nobody came."})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["complaintId"] == "complaint-1"
        assert body["session"]["id"] == "session-1"
        assert body["session"]["completionDisputed"] is True
        assert body["session"]["awaitingConfirmation"] is False
        assert body["session"]["patientConfirmedAt"] is None
        assert list(store.writes[0]) == ["completionDisputedAt"]

    def test_it_files_one_complaint_for_the_visit(self, patient_client, mock_db):
        Store(mock_db)

        patient_client.post(DISPUTE, json={"description": "  Nobody came.  "})

        mock_db.complaint.create.assert_awaited_once()
        data = mock_db.complaint.create.await_args.kwargs["data"]
        assert data == {
            "type": "patient",
            "complainantId": "patient-1",
            "complainantName": MOCK_PATIENT.name,
            "againstId": MOCK_THERAPIST_PROFILE.userId,
            "againstName": MOCK_THERAPIST_PROFILE.name,
            "category": "Session not completed",
            "priority": "Normal",
            "description": "Nobody came.",
            "bookingId": "session-1",
        }

    def test_admin_is_told_about_the_complaint(self, patient_client, mock_db):
        Store(mock_db)

        patient_client.post(DISPUTE, json={})

        row = mock_db.adminnotification.create.await_args.kwargs["data"]
        assert row["category"] == "complaint"
        assert row["actionId"] == "complaint-1"

    @pytest.mark.parametrize("body", [None, {}, {"description": None}, {"description": "   "}])
    def test_the_note_is_optional_and_a_default_stands_in(self, patient_client, mock_db, body):
        Store(mock_db)

        response = (
            patient_client.post(DISPUTE) if body is None else patient_client.post(DISPUTE, json=body)
        )

        assert response.status_code == 200, response.text
        data = mock_db.complaint.create.await_args.kwargs["data"]
        assert data["description"] == session_completion.DISPUTE_DEFAULT_DESCRIPTION

    def test_the_note_is_capped_at_500_characters(self, patient_client, mock_db):
        Store(mock_db)

        assert patient_client.post(DISPUTE, json={"description": "x" * 500}).status_code == 200
        assert patient_client.post(DISPUTE, json={"description": "x" * 501}).status_code == 422

    def test_disputing_again_files_nothing_new(self, patient_client, mock_db):
        store = Store(mock_db)

        first = patient_client.post(DISPUTE, json={"description": "Nobody came."})
        stamped = store.row.completionDisputedAt
        mock_db.complaint.find_first.return_value = SimpleNamespace(id="complaint-1")
        second = patient_client.post(DISPUTE, json={"description": "Again."})

        assert (first.status_code, second.status_code) == (200, 200)
        assert second.json()["complaintId"] == "complaint-1"
        assert store.row.completionDisputedAt == stamped
        assert len(store.writes) == 1
        mock_db.complaint.create.assert_awaited_once()

    def test_an_existing_dispute_complaint_is_looked_up_by_booking_and_complainant(
        self, patient_client, mock_db
    ):
        Store(mock_db)

        patient_client.post(DISPUTE, json={})

        assert mock_db.complaint.find_first.await_args.kwargs["where"] == {
            "complainantId": "patient-1",
            "bookingId": "session-1",
            "category": "Session not completed",
        }

    def test_a_dispute_whose_complaint_failed_is_still_recorded_and_retries_it(
        self, patient_client, mock_db
    ):
        store = Store(mock_db)
        mock_db.complaint.create.side_effect = RuntimeError("db down")

        first = patient_client.post(DISPUTE, json={})

        assert first.status_code == 200
        assert first.json()["complaintId"] is None
        assert first.json()["session"]["completionDisputed"] is True
        assert store.row.completionDisputedAt is not None

        mock_db.complaint.create.side_effect = store._create_complaint
        again = patient_client.post(DISPUTE, json={})

        assert again.json()["complaintId"] == "complaint-1"
        assert len(store.writes) == 1

    def test_a_confirmed_visit_cannot_be_disputed(self, patient_client, mock_db):
        store = Store(mock_db, patientConfirmedAt=CONFIRMED_AT)

        response = patient_client.post(DISPUTE, json={})

        assert response.status_code == 409
        assert response.json()["detail"] == "This visit was already confirmed."
        assert store.writes == []
        mock_db.complaint.create.assert_not_awaited()

    def test_a_confirm_that_wins_the_race_blocks_the_dispute(self, patient_client, mock_db):
        store = Store(mock_db)

        async def lose_the_race(*, where, data):
            store.row.patientConfirmedAt = CONFIRMED_AT
            return 0

        mock_db.session.update_many.side_effect = lose_the_race

        response = patient_client.post(DISPUTE, json={})

        assert response.status_code == 409
        mock_db.complaint.create.assert_not_awaited()

    @pytest.mark.parametrize("status", ["SCHEDULED", "IN_PROGRESS", "CANCELLED"])
    def test_only_a_completed_visit_can_be_disputed(self, patient_client, mock_db, status):
        store = Store(mock_db, status=status)

        response = patient_client.post(DISPUTE, json={})

        assert response.status_code == 409
        assert response.json()["detail"] == NOT_COMPLETED
        assert store.writes == []

    def test_someone_elses_visit_is_not_found(self, patient_client, mock_db):
        Store(mock_db, patientId="patient-2")

        assert patient_client.post(DISPUTE, json={}).status_code == 404

    @pytest.mark.parametrize("who", ["therapist_client", "admin_client"])
    def test_only_a_patient_can_dispute(self, request, mock_db, who):
        client = request.getfixturevalue(who)
        store = Store(mock_db)

        response = client.post(DISPUTE, json={})

        assert response.status_code == 403
        assert store.writes == []
        mock_db.complaint.create.assert_not_awaited()

    def test_a_confirm_after_a_dispute_is_refused_with_the_dispute_message(
        self, patient_client, mock_db, notified
    ):
        Store(mock_db)

        patient_client.post(DISPUTE, json={})
        response = patient_client.post(CONFIRM)

        assert response.status_code == 409
        assert response.json()["detail"] == DISPUTED


# ── PUT /admin/bookings/{id}/completion ─────────────────────────────────────


class TestAdminCompletion:
    def test_admin_confirms_a_disputed_visit_and_the_dispute_stays_as_history(
        self, admin_client, mock_db
    ):
        store = Store(mock_db, completionDisputedAt=DISPUTED_AT)

        response = admin_client.put(ADMIN_COMPLETION, json={"confirmed": True})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["patientConfirmedAt"] is not None
        assert body["completionDisputed"] is True
        assert body["awaitingConfirmation"] is False
        assert store.row.completionDisputedAt == DISPUTED_AT
        assert list(store.writes[0]) == ["patientConfirmedAt"]
        assert mock_db.activitylog.create.await_args.kwargs["data"]["action"] == (
            "SESSION_COMPLETION_CONFIRMED"
        )

    def test_confirming_an_unanswered_visit_works_too(self, admin_client, mock_db):
        Store(mock_db)

        body = admin_client.put(ADMIN_COMPLETION, json={"confirmed": True}).json()

        assert body["patientConfirmedAt"] is not None
        assert body["awaitingConfirmation"] is False

    def test_an_existing_confirmation_keeps_its_time(self, admin_client, mock_db):
        store = Store(mock_db, patientConfirmedAt=CONFIRMED_AT)

        response = admin_client.put(ADMIN_COMPLETION, json={"confirmed": True})

        assert response.status_code == 200
        assert store.row.patientConfirmedAt == CONFIRMED_AT
        assert store.writes == []
        mock_db.activitylog.create.assert_not_awaited()

    def test_false_keeps_a_dispute_standing_and_writes_nothing(self, admin_client, mock_db):
        store = Store(mock_db, completionDisputedAt=DISPUTED_AT)

        response = admin_client.put(ADMIN_COMPLETION, json={"confirmed": False})

        assert response.status_code == 200
        body = response.json()
        assert body["completionDisputed"] is True
        assert body["patientConfirmedAt"] is None
        assert store.writes == []

    def test_false_never_undoes_a_confirmation(self, admin_client, mock_db):
        store = Store(mock_db, patientConfirmedAt=CONFIRMED_AT)

        response = admin_client.put(ADMIN_COMPLETION, json={"confirmed": False})

        assert response.status_code == 200
        assert response.json()["patientConfirmedAt"] is not None
        assert store.writes == []

    def test_the_therapist_is_not_sent_the_patients_confirmation(
        self, admin_client, mock_db, notified
    ):
        Store(mock_db)

        admin_client.put(ADMIN_COMPLETION, json={"confirmed": True})

        notified.assert_not_awaited()

    def test_a_missing_booking_is_404(self, admin_client, mock_db):
        mock_db.session.find_unique.return_value = None

        response = admin_client.put(ADMIN_COMPLETION, json={"confirmed": True})

        assert response.status_code == 404

    @pytest.mark.parametrize("status", ["SCHEDULED", "IN_PROGRESS", "CANCELLED"])
    def test_a_visit_that_is_not_completed_is_400(self, admin_client, mock_db, status):
        store = Store(mock_db, status=status)

        response = admin_client.put(ADMIN_COMPLETION, json={"confirmed": True})

        assert response.status_code == 400
        assert response.json()["detail"] == NOT_COMPLETED
        assert store.writes == []

    def test_the_body_must_say_which(self, admin_client, mock_db):
        Store(mock_db)

        assert admin_client.put(ADMIN_COMPLETION, json={}).status_code == 422

    def test_it_is_admin_only(self, patient_client, mock_db):
        store = Store(mock_db)

        response = patient_client.put(ADMIN_COMPLETION, json={"confirmed": True})

        assert response.status_code == 403
        assert store.writes == []


# ── a reset visit starts over ───────────────────────────────────────────────


class TestReset:
    def test_a_reset_visit_forgets_what_the_patient_said_about_the_old_end(
        self, admin_client, mock_db
    ):
        Store(mock_db, patientConfirmedAt=CONFIRMED_AT, completionDisputedAt=DISPUTED_AT)
        mock_db.session.update.return_value = _row(status="SCHEDULED", endedAt=None)
        mock_db.payment.find_many.return_value = []

        response = admin_client.post("/api/v1/admin/sessions/session-1/reset")

        assert response.status_code == 200, response.text
        data = mock_db.session.update.await_args.kwargs["data"]
        assert data["patientConfirmedAt"] is None
        assert data["completionDisputedAt"] is None
        assert response.json()["awaitingConfirmation"] is False
