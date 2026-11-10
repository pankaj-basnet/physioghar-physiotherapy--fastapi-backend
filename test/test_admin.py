from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_USER, MOCK_ADMIN, MOCK_SESSION

NOW = datetime(2024, 6, 15, 10, 30, 0)

MOCK_THERAPIST_USER_WITH_PROFILE = SimpleNamespace(
    id="therapist-user-1",
    name="Test Therapist",
    email="therapist@test.com",
    password="$2b$12$LJ3m4ys3Lk0TSwHlOR./YuVF4vj4G.hC3sVJfFJkVixRClvD1zBWe",
    role="THERAPIST",
    city="Kathmandu",
    phone="9800000002",
    specialty="Physiotherapy",
    status="APPROVED",
    referralCode=None,
    createdAt=NOW,
    updatedAt=NOW,
    therapist=SimpleNamespace(
        id="therapist-1",
        userId="therapist-user-1",
        name="Dr. Therapist",
        specialty="Physiotherapy",
        city="Kathmandu",
        gender="Male",
        rating=4.5,
        reviews=10,
        price=1500.0,
        experience=5,
        bio="Experienced physiotherapist",
        mediaUrls=None,
        createdAt=NOW,
        updatedAt=NOW,
        verifications=[
            SimpleNamespace(
                id="ver-1",
                documentType="NMC license",
                documentUrl="/uploads/applications/sig/abc.pdf",
                fileName="license.pdf",
                fileSize=2048,
                status="Verified",
                note=None,
            ),
        ],
    ),
)


class TestListUsers:
    def test_list_users(self, admin_client, mock_db):
        mock_db.user.find_many.return_value = [MOCK_PATIENT, MOCK_THERAPIST_USER]

        response = admin_client.get("/api/v1/admin/users")

        assert response.status_code == 200
        body = response.json()
        assert len(body) == 2
        assert body[0]["id"] == "patient-1"

    def test_list_users_filter_by_role(self, admin_client, mock_db):
        mock_db.user.find_many.return_value = [MOCK_THERAPIST_USER]

        response = admin_client.get("/api/v1/admin/users?role=THERAPIST")

        assert response.status_code == 200
        assert len(response.json()) == 1
        assert response.json()[0]["role"] == "THERAPIST"

    def test_list_users_forbidden_for_non_admin(self, patient_client):
        response = patient_client.get("/api/v1/admin/users")
        assert response.status_code == 403


class TestUpdateUserStatus:
    def test_update_status(self, admin_client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        mock_db.user.update.return_value = MOCK_PATIENT

        response = admin_client.put(
            "/api/v1/admin/users/patient-1/status?new_status=APPROVED"
        )

        assert response.status_code == 200
        assert response.json()["id"] == "patient-1"

    def test_update_status_forbidden_for_non_admin(self, patient_client):
        response = patient_client.put(
            "/api/v1/admin/users/patient-1/status?new_status=APPROVED"
        )

        assert response.status_code == 403

    def test_update_status_not_found(self, admin_client, mock_db):
        mock_db.user.find_unique.return_value = None

        response = admin_client.put(
            "/api/v1/admin/users/unknown/status?new_status=APPROVED"
        )

        assert response.status_code == 404


class TestListPendingTherapists:
    def test_list_pending_therapists(self, admin_client, mock_db):
        mock_db.user.find_many.return_value = [MOCK_THERAPIST_USER]

        response = admin_client.get("/api/v1/admin/therapists/pending")

        assert response.status_code == 200
        assert len(response.json()) == 1
        assert response.json()[0]["role"] == "THERAPIST"

    def test_list_pending_empty(self, admin_client, mock_db):
        mock_db.user.find_many.return_value = []

        response = admin_client.get("/api/v1/admin/therapists/pending")

        assert response.status_code == 200
        assert response.json() == []

    def test_list_pending_forbidden_for_non_admin(self, patient_client):
        response = patient_client.get("/api/v1/admin/therapists/pending")
        assert response.status_code == 403


class TestListTherapistsAdmin:
    def test_list_therapists(self, admin_client, mock_db):
        mock_db.user.count.return_value = 1
        mock_db.user.find_many.return_value = [MOCK_THERAPIST_USER_WITH_PROFILE]
        mock_db.session.count.return_value = 5

        response = admin_client.get("/api/v1/admin/therapists")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert len(body["items"]) == 1
        assert body["items"][0]["name"] == "Test Therapist"
        assert body["items"][0]["specialty"] == "Physiotherapy"
        assert body["items"][0]["sessions"] == 5
        assert body["items"][0]["status"] == "Verified"

    def test_list_therapists_with_pagination(self, admin_client, mock_db):
        mock_db.user.count.return_value = 20
        mock_db.user.find_many.return_value = [MOCK_THERAPIST_USER_WITH_PROFILE]
        mock_db.session.count.return_value = 3

        response = admin_client.get("/api/v1/admin/therapists?skip=0&limit=10")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 20
        assert len(body["items"]) == 1

    def test_list_therapists_with_search(self, admin_client, mock_db):
        mock_db.user.count.return_value = 1
        mock_db.user.find_many.return_value = [MOCK_THERAPIST_USER_WITH_PROFILE]
        mock_db.session.count.return_value = 0

        response = admin_client.get("/api/v1/admin/therapists?search=Test")

        assert response.status_code == 200
        assert response.json()["total"] == 1

    def test_list_therapists_empty(self, admin_client, mock_db):
        mock_db.user.count.return_value = 0
        mock_db.user.find_many.return_value = []

        response = admin_client.get("/api/v1/admin/therapists")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 0
        assert body["items"] == []

    def test_list_therapists_forbidden_for_non_admin(self, patient_client):
        response = patient_client.get("/api/v1/admin/therapists")
        assert response.status_code == 403


class TestUpdateTherapistAdmin:
    def test_update_therapist(self, admin_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_USER_WITH_PROFILE.therapist
        mock_db.therapist.update.return_value = MOCK_THERAPIST_USER_WITH_PROFILE.therapist
        mock_db.user.update.return_value = MOCK_THERAPIST_USER_WITH_PROFILE
        mock_db.user.find_unique.return_value = MOCK_THERAPIST_USER_WITH_PROFILE
        mock_db.session.count.return_value = 5

        response = admin_client.put(
            "/api/v1/admin/therapists/therapist-1",
            json={"name": "Updated Name"},
        )

        assert response.status_code == 200
        assert response.json()["id"] == "therapist-1"

    def test_update_therapist_not_found(self, admin_client, mock_db):
        mock_db.therapist.find_unique.return_value = None

        response = admin_client.put(
            "/api/v1/admin/therapists/unknown",
            json={"name": "Updated Name"},
        )

        assert response.status_code == 404

    def test_update_therapist_forbidden_for_non_admin(self, patient_client):
        response = patient_client.put(
            "/api/v1/admin/therapists/therapist-1",
            json={"name": "Updated Name"},
        )
        assert response.status_code == 403


class TestDeleteTherapistAdmin:
    def test_delete_therapist(self, admin_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_USER_WITH_PROFILE.therapist
        mock_db.therapist.delete.return_value = None
        mock_db.user.delete.return_value = None

        response = admin_client.delete("/api/v1/admin/therapists/therapist-1")

        assert response.status_code == 204

    def test_delete_therapist_not_found(self, admin_client, mock_db):
        mock_db.therapist.find_unique.return_value = None

        response = admin_client.delete("/api/v1/admin/therapists/unknown")

        assert response.status_code == 404

    def test_delete_therapist_forbidden_for_non_admin(self, patient_client):
        response = patient_client.delete("/api/v1/admin/therapists/therapist-1")
        assert response.status_code == 403


class TestApproveRejectTherapist:
    def test_approve_therapist(self, admin_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_USER_WITH_PROFILE.therapist
        mock_db.user.find_unique.return_value = MOCK_THERAPIST_USER_WITH_PROFILE
        mock_db.user.update.return_value = MOCK_THERAPIST_USER_WITH_PROFILE
        mock_db.verification.update_many.return_value = None
        mock_db.verification.find_many.return_value = []
        mock_db.session.count.return_value = 0

        response = admin_client.put("/api/v1/admin/therapists/therapist-1/approve")

        assert response.status_code == 200
        assert response.json()["id"] == "therapist-1"
        mock_db.user.update.assert_awaited_once_with(
            where={"id": "therapist-user-1"}, data={"status": "APPROVED"}
        )
        mock_db.verification.update_many.assert_awaited_once_with(
            where={"therapistId": "therapist-1", "status": "Pending review"},
            data={"status": "Verified"},
        )

    def test_approve_by_user_id(self, admin_client, mock_db):
        # The admin list is keyed by user id for profile-less pending therapists.
        mock_db.therapist.find_unique.return_value = None
        mock_db.user.find_unique.return_value = MOCK_THERAPIST_USER
        mock_db.user.update.return_value = MOCK_THERAPIST_USER
        mock_db.verification.find_many.return_value = []
        mock_db.session.count.return_value = 0

        response = admin_client.put(
            "/api/v1/admin/therapists/therapist-user-1/approve"
        )

        assert response.status_code == 200
        assert response.json()["id"] == "therapist-user-1"
        mock_db.user.update.assert_awaited_once_with(
            where={"id": "therapist-user-1"}, data={"status": "APPROVED"}
        )

    def test_reject_therapist_with_note(self, admin_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_USER_WITH_PROFILE.therapist
        mock_db.user.find_unique.return_value = MOCK_THERAPIST_USER_WITH_PROFILE
        mock_db.user.update.return_value = MOCK_THERAPIST_USER_WITH_PROFILE
        mock_db.verification.update_many.return_value = None
        mock_db.verification.find_many.return_value = []
        mock_db.session.count.return_value = 0

        response = admin_client.put(
            "/api/v1/admin/therapists/therapist-1/reject",
            json={"note": "License could not be verified"},
        )

        assert response.status_code == 200
        mock_db.user.update.assert_awaited_once_with(
            where={"id": "therapist-user-1"}, data={"status": "REJECTED"}
        )
        mock_db.verification.update_many.assert_awaited_once_with(
            where={"therapistId": "therapist-1", "status": "Pending review"},
            data={"status": "Rejected", "note": "License could not be verified"},
        )

    def test_reject_not_found(self, admin_client, mock_db):
        mock_db.therapist.find_unique.return_value = None
        mock_db.user.find_unique.return_value = None

        response = admin_client.put(
            "/api/v1/admin/therapists/unknown/reject", json={"note": ""}
        )

        assert response.status_code == 404

    def test_approve_forbidden_for_non_admin(self, patient_client):
        response = patient_client.put("/api/v1/admin/therapists/therapist-1/approve")
        assert response.status_code == 403


MOCK_PATIENT_WITH_SESSIONS = SimpleNamespace(
    id="patient-1",
    name="Test Patient",
    email="patient@test.com",
    password="$2b$12$LJ3m4ys3Lk0TSwHlOR./YuVF4vj4G.hC3sVJfFJkVixRClvD1zBWe",
    role="PATIENT",
    city="Kathmandu",
    phone="9800000001",
    specialty=None,
    status="APPROVED",
    referralCode="SAHA-TEST1234",
    createdAt=NOW,
    updatedAt=NOW,
)

MOCK_SESSION_FOR_PATIENT = SimpleNamespace(
    id="session-1",
    therapistId="therapist-1",
    patientId="patient-1",
    date=NOW,
    time="10:00",
    type="HOME_VISIT",
    status="COMPLETED",
    address="Test Address",
    fee=1500.0,
    notes=None,
    createdAt=NOW,
    updatedAt=NOW,
    therapist=MOCK_THERAPIST_USER_WITH_PROFILE.therapist,
)


class TestListPatientsAdmin:
    def test_list_patients(self, admin_client, mock_db):
        mock_db.user.count.return_value = 1
        mock_db.user.find_many.return_value = [MOCK_PATIENT_WITH_SESSIONS]
        mock_db.session.find_many.return_value = [MOCK_SESSION_FOR_PATIENT]

        response = admin_client.get("/api/v1/admin/patients")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert len(body["items"]) == 1
        assert body["items"][0]["name"] == "Test Patient"
        assert body["items"][0]["sessions"] == 1
        assert body["items"][0]["therapist"] == "Dr. Therapist"
        assert body["items"][0]["isActive"] is True

    def test_list_patients_with_pagination(self, admin_client, mock_db):
        mock_db.user.count.return_value = 20
        mock_db.user.find_many.return_value = [MOCK_PATIENT_WITH_SESSIONS]
        mock_db.session.find_many.return_value = []

        response = admin_client.get("/api/v1/admin/patients?skip=0&limit=10")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 20
        assert len(body["items"]) == 1

    def test_list_patients_with_search(self, admin_client, mock_db):
        mock_db.user.count.return_value = 1
        mock_db.user.find_many.return_value = [MOCK_PATIENT_WITH_SESSIONS]
        mock_db.session.find_many.return_value = []

        response = admin_client.get("/api/v1/admin/patients?search=Test")

        assert response.status_code == 200
        assert response.json()["total"] == 1

    def test_list_patients_empty(self, admin_client, mock_db):
        mock_db.user.count.return_value = 0
        mock_db.user.find_many.return_value = []

        response = admin_client.get("/api/v1/admin/patients")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 0
        assert body["items"] == []

    def test_list_patients_forbidden_for_non_admin(self, patient_client):
        response = patient_client.get("/api/v1/admin/patients")
        assert response.status_code == 403


class TestUpdatePatientAdmin:
    def test_update_patient(self, admin_client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT_WITH_SESSIONS
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.session.find_many.return_value = []

        response = admin_client.put(
            "/api/v1/admin/patients/patient-1",
            json={"name": "Updated Patient"},
        )

        assert response.status_code == 200
        assert response.json()["id"] == "patient-1"

    def test_update_patient_not_found(self, admin_client, mock_db):
        mock_db.user.find_unique.return_value = None

        response = admin_client.put(
            "/api/v1/admin/patients/unknown",
            json={"name": "Updated"},
        )

        assert response.status_code == 404

    def test_update_patient_forbidden_for_non_admin(self, patient_client):
        response = patient_client.put(
            "/api/v1/admin/patients/patient-1",
            json={"name": "Updated"},
        )
        assert response.status_code == 403


class TestDeletePatientAdmin:
    def test_delete_patient(self, admin_client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT_WITH_SESSIONS
        mock_db.user.delete.return_value = None

        response = admin_client.delete("/api/v1/admin/patients/patient-1")

        assert response.status_code == 204

    def test_delete_patient_not_found(self, admin_client, mock_db):
        mock_db.user.find_unique.return_value = None

        response = admin_client.delete("/api/v1/admin/patients/unknown")

        assert response.status_code == 404

    def test_delete_patient_forbidden_for_non_admin(self, patient_client):
        response = patient_client.delete("/api/v1/admin/patients/patient-1")
        assert response.status_code == 403


class TestAdminBookings:
    def test_list_bookings_filters_by_patient(self, admin_client, mock_db):
        from types import SimpleNamespace

        mock_db.session.find_many.return_value = [
            SimpleNamespace(
                **{
                    **{k: getattr(MOCK_SESSION, k) for k in ("id", "patientId", "therapistId", "date", "time", "type", "status", "address", "fee", "notes", "createdAt", "updatedAt")},
                    "patient": SimpleNamespace(id="patient-1", name="John Doe", phone="9800000001"),
                    "therapist": SimpleNamespace(
                        id="therapist-1",
                        name="Dr. Jane Smith",
                        user=SimpleNamespace(name="Dr. Jane Smith", phone="9800000002"),
                    ),
                }
            )
        ]
        mock_db.session.count.return_value = 1

        response = admin_client.get("/api/v1/admin/bookings?patientId=patient-1")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        assert body["items"][0]["patientId"] == "patient-1"
        captured_kwargs = mock_db.session.find_many.call_args.kwargs
        assert captured_kwargs["where"]["patientId"] == "patient-1"

    def test_list_bookings_allows_missing_phone_numbers(self, admin_client, mock_db):
        """Phone is optional (Google sign-ups have none); it must not 500 the list."""
        from types import SimpleNamespace

        mock_db.session.find_many.return_value = [
            SimpleNamespace(
                **{
                    **{k: getattr(MOCK_SESSION, k) for k in ("id", "patientId", "therapistId", "date", "time", "type", "status", "address", "fee", "notes", "createdAt", "updatedAt")},
                    "patient": SimpleNamespace(id="patient-1", name="John Doe", phone=None),
                    "therapist": SimpleNamespace(id="therapist-1", name="Dr. Jane Smith", userId="user-2"),
                }
            )
        ]
        mock_db.session.count.return_value = 1
        mock_db.user.find_unique.return_value = SimpleNamespace(name="Dr. Jane Smith", phone=None)

        response = admin_client.get("/api/v1/admin/bookings")

        assert response.status_code == 200
        item = response.json()["items"][0]
        assert item["patientPhone"] == ""
        assert item["therapistPhone"] == ""

    def test_bookings_forbidden_for_non_admin(self, patient_client):
        response = patient_client.get("/api/v1/admin/bookings")
        assert response.status_code == 403

    def test_bookings_search_matches_booking_ref(self, admin_client, mock_db):
        mock_db.session.find_many.return_value = []
        mock_db.session.count.return_value = 0

        response = admin_client.get("/api/v1/admin/bookings?search=bk-ABC123XY")

        assert response.status_code == 200
        captured_kwargs = mock_db.session.find_many.call_args.kwargs
        assert captured_kwargs["where"] == {"id": {"endsWith": "abc123xy", "mode": "insensitive"}}


class TestVisitLengthSummary:
    def test_averages_actual_and_the_delta_from_plan(self):
        from app.services.admin import summarise_visit_lengths

        rows = [
            SimpleNamespace(durationMinutes=45, plannedMinutes=60),
            SimpleNamespace(durationMinutes=70, plannedMinutes=60),
            SimpleNamespace(durationMinutes=90, plannedMinutes=60),
        ]

        avg_actual, avg_delta, count = summarise_visit_lengths(rows)

        assert avg_actual == 68  # (45 + 70 + 90) / 3 = 68.33
        assert avg_delta == 8  # (-15 + 10 + 30) / 3 = 8.33
        assert count == 3

    def test_pre_timer_rows_are_skipped_not_counted_as_zero(self):
        from app.services.admin import summarise_visit_lengths

        rows = [
            SimpleNamespace(durationMinutes=None, plannedMinutes=60),
            SimpleNamespace(durationMinutes=30, plannedMinutes=60),
        ]

        avg_actual, avg_delta, count = summarise_visit_lengths(rows)

        assert avg_actual == 30
        assert avg_delta == -30
        assert count == 1

    def test_no_timed_visits_reads_as_zero(self):
        from app.services.admin import summarise_visit_lengths

        assert summarise_visit_lengths([]) == (0, 0, 0)


class TestSessionResetAdmin:
    def _completed(self):
        now = NOW
        return SimpleNamespace(
            id="session-1",
            therapistId="therapist-1",
            patientId="patient-1",
            familyMemberId=None,
            clinicId=None,
            date=NOW,
            time="10:00",
            type="HOME_VISIT",
            status="COMPLETED",
            address="Test Address",
            latitude=None,
            longitude=None,
            landmark=None,
            fee=1500.0,
            startedAt=NOW - timedelta(minutes=45),
            endedAt=NOW,
            durationMinutes=45,
            plannedMinutes=60,
            createdAt=NOW,
            updatedAt=NOW,
            therapist=SimpleNamespace(
                id="therapist-1",
                userId="therapist-user-1",
                name="Dr. Jane Smith",
                specialty="Physiotherapy",
                city="Kathmandu",
                gender="Female",
                licenseNumber=None,
                rating=4.5,
                reviews=10,
                price=1500.0,
                experience=5,
                bio="",
                mediaUrls=None,
                createdAt=NOW,
                updatedAt=NOW,
            ),
            patient=SimpleNamespace(name="John Doe", phone="9800000001", patientProfile=None),
            familyMember=None,
            review=None,
        )

    def test_admin_resets_a_completed_visit_back_to_scheduled(self, admin_client, mock_db):
        mock_db.session.find_unique.return_value = self._completed()
        mock_db.session.update.return_value = SimpleNamespace(
            **{**vars(self._completed()), "status": "SCHEDULED", "startedAt": None, "endedAt": None, "durationMinutes": None, "plannedMinutes": None}
        )
        mock_db.payment.find_many.return_value = []
        mock_db.activitylog.create = AsyncMock()

        response = admin_client.post("/api/v1/admin/sessions/session-1/reset")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "SCHEDULED"
        assert body["durationMinutes"] is None
        assert body["startedAt"] is None
        assert body["endedAt"] is None
        mock_db.session.update.assert_awaited_once()
        assert mock_db.session.update.await_args.kwargs["data"]["status"] == "SCHEDULED"

    def test_reset_of_a_visit_that_is_not_completed_is_refused(self, admin_client, mock_db):
        mock_db.session.find_unique.return_value = SimpleNamespace(
            **{**vars(self._completed()), "status": "SCHEDULED"}
        )

        response = admin_client.post("/api/v1/admin/sessions/session-1/reset")

        assert response.status_code == 409
        assert "completed" in response.json()["detail"]

    def test_reset_is_admin_only(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = self._completed()

        response = patient_client.post("/api/v1/admin/sessions/session-1/reset")

        assert response.status_code == 403
        mock_db.session.find_unique.assert_not_awaited()


class TestVisitLengthSummary:
    def test_averages_actual_and_the_delta_from_plan(self):
        from app.services.admin import summarise_visit_lengths

        rows = [
            SimpleNamespace(durationMinutes=45, plannedMinutes=60),
            SimpleNamespace(durationMinutes=70, plannedMinutes=60),
            SimpleNamespace(durationMinutes=90, plannedMinutes=60),
        ]

        avg_actual, avg_delta, count = summarise_visit_lengths(rows)

        assert avg_actual == 68  # (45 + 70 + 90) / 3 = 68.33
        assert avg_delta == 8  # (-15 + 10 + 30) / 3 = 8.33
        assert count == 3

    def test_pre_timer_rows_are_skipped_not_counted_as_zero(self):
        from app.services.admin import summarise_visit_lengths

        rows = [
            SimpleNamespace(durationMinutes=None, plannedMinutes=60),
            SimpleNamespace(durationMinutes=30, plannedMinutes=60),
        ]

        avg_actual, avg_delta, count = summarise_visit_lengths(rows)

        assert avg_actual == 30
        assert avg_delta == -30
        assert count == 1

    def test_no_timed_visits_reads_as_zero(self):
        from app.services.admin import summarise_visit_lengths

        assert summarise_visit_lengths([]) == (0, 0, 0)


class TestRunningVisitsAdmin:
    def _running(self, started_minutes_ago=70, planned=60):
        from datetime import datetime, timedelta, timezone

        return SimpleNamespace(
            id="session-1",
            patientId="patient-1",
            therapistId="therapist-1",
            date=datetime(2026, 10, 23),
            time="10:00",
            type="HOME_VISIT",
            status="IN_PROGRESS",
            startedAt=datetime.now(timezone.utc)
            - timedelta(minutes=started_minutes_ago),
            plannedMinutes=planned,
            patient=SimpleNamespace(name="John Doe", phone="9800000001"),
            therapist=SimpleNamespace(
                name="Dr. Jane Smith",
                user=SimpleNamespace(phone="9800000002"),
            ),
        )

    def test_lists_running_visits_with_elapsed_and_overrun(self, admin_client, mock_db):
        # First find_many is the stale sweep, second is the list itself.
        mock_db.session.find_many.side_effect = [[], [self._running()]]

        response = admin_client.get("/api/v1/admin/running-visits")

        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 1
        item = body["items"][0]
        assert item["patient"] == "John Doe"
        assert item["therapist"] == "Dr. Jane Smith"
        assert item["therapistPhone"] == "9800000002"
        assert item["sessionType"] == "Home Visit"
        assert item["plannedMinutes"] == 60
        # The elapsed snapshot is generous either side of the boundary.
        assert item["elapsedMinutes"] >= 69
        assert item["overrunMinutes"] >= 9
        assert item["startedAt"]

    def test_a_visit_without_a_start_instant_has_no_elapsed(self, admin_client, mock_db):
        running = self._running()
        running.startedAt = None
        mock_db.session.find_many.side_effect = [[], [running]]

        response = admin_client.get("/api/v1/admin/running-visits")

        item = response.json()["items"][0]
        assert item["elapsedMinutes"] is None
        assert item["overrunMinutes"] == 0

    def test_running_visits_forbidden_for_non_admin(self, patient_client):
        response = patient_client.get("/api/v1/admin/running-visits")
        assert response.status_code == 403


class TestEarningsTrendAdmin:
    def test_earnings_trend(self, admin_client, mock_db):
        from datetime import datetime, timezone
        from types import SimpleNamespace

        now = datetime.now(timezone.utc)
        mock_db.payment.find_many.return_value = [
            SimpleNamespace(id="p1", amount=1000.0, status="COMPLETED", createdAt=now),
            SimpleNamespace(id="p2", amount=500.0, status="COMPLETED", createdAt=now),
        ]

        response = admin_client.get("/api/v1/admin/dashboard/earnings-trend")

        assert response.status_code == 200
        body = response.json()
        assert len(body["daily"]) == 14
        assert len(body["weekly"]) == 8
        assert len(body["monthly"]) == 6
        assert body["daily"][-1]["amount"] == 1500.0
        assert body["weekly"][-1]["amount"] == 1500.0
        assert body["monthly"][-1]["amount"] == 1500.0
        assert all("label" in p and "amount" in p for p in body["daily"])

    def test_earnings_trend_forbidden_for_non_admin(self, patient_client):
        response = patient_client.get("/api/v1/admin/dashboard/earnings-trend")
        assert response.status_code == 403


class TestVerificationApproval:
    def _verification(self):
        return SimpleNamespace(
            id="ver-1",
            therapistId="therapist-1",
            therapist=SimpleNamespace(
                id="therapist-1",
                name="Dr. Therapist",
                user=SimpleNamespace(
                    id="therapist-user-1",
                    name="Dr. Therapist",
                    email="therapist@test.com",
                    phone="9800000002",
                    status="PENDING",
                ),
            ),
            documentType="NMC license",
            documentUrl="http://example.com/doc.pdf",
            fileName="license.pdf",
            fileSize=1024,
            uploaded=NOW,
            expires=None,
            status="Pending review",
            note=None,
            severity="Medium",
            reportedBy="Self-signup",
            phone=None,
            createdAt=NOW,
            updatedAt=NOW,
        )

    def test_approve_verification_sets_user_approved(self, admin_client, mock_db):
        verification = self._verification()
        mock_db.verification.find_unique.return_value = verification
        mock_db.verification.update.return_value = verification

        response = admin_client.put(
            "/api/v1/admin/verifications/ver-1", json={"status": "Verified"}
        )

        assert response.status_code == 200
        mock_db.user.update.assert_called_once_with(
            where={"id": "therapist-user-1"},
            data={"status": "APPROVED"},
        )

    def test_reject_verification_sets_user_rejected(self, admin_client, mock_db):
        verification = self._verification()
        mock_db.verification.find_unique.return_value = verification
        mock_db.verification.update.return_value = verification

        response = admin_client.put(
            "/api/v1/admin/verifications/ver-1", json={"status": "Rejected", "note": "Invalid"}
        )

        assert response.status_code == 200
        mock_db.user.update.assert_called_once_with(
            where={"id": "therapist-user-1"},
            data={"status": "REJECTED"},
        )

    def test_other_status_does_not_touch_user(self, admin_client, mock_db):
        verification = self._verification()
        mock_db.verification.find_unique.return_value = verification
        mock_db.verification.update.return_value = verification

        response = admin_client.put(
            "/api/v1/admin/verifications/ver-1", json={"status": "Expiring soon"}
        )

        assert response.status_code == 200
        mock_db.user.update.assert_not_called()
