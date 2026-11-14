from app.config import settings
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from .conftest import MOCK_PATIENT, MOCK_SESSION, MOCK_THERAPIST_PROFILE

FUTURE_DATE = datetime(2027, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
PAST_DATE = datetime(2024, 1, 15, 10, 30, 0, tzinfo=timezone.utc)


def make_session(date=FUTURE_DATE, time="10:00", status="SCHEDULED"):
    return MOCK_SESSION.__class__(
        id=MOCK_SESSION.id,
        therapistId=MOCK_SESSION.therapistId,
        patientId=MOCK_SESSION.patientId,
        date=date,
        time=time,
        type=MOCK_SESSION.type,
        status=status,
        address=MOCK_SESSION.address,
        fee=MOCK_SESSION.fee,
        notes=MOCK_SESSION.notes,
        createdAt=MOCK_SESSION.createdAt,
        updatedAt=MOCK_SESSION.updatedAt,
    )


class TestPatientDashboard:
    def test_dashboard_success(self, patient_client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        mock_db.session.count.return_value = 5
        mock_db.session.find_many.return_value = [make_session()]
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE

        response = patient_client.get("/api/v1/patients/me/dashboard")

        assert response.status_code == 200
        body = response.json()
        assert body["name"] == "Test Patient"
        assert body["totalSessions"] == 5
        assert body["completedSessions"] == 5
        assert body["upcomingSessions"] == 5
        assert body["referralCode"] == "SAHA-TEST1234"
        assert body["referralLink"] == f"{settings.app_public_url}/r/SAHA-TEST1234"
        assert body["nextSession"]["therapistName"] == "Dr. Therapist"
        assert body["nextSession"]["therapistId"] == "therapist-1"

    def test_dashboard_ignores_past_sessions(self, patient_client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        mock_db.session.count.return_value = 1
        mock_db.session.find_many.return_value = [make_session(date=PAST_DATE)]

        response = patient_client.get("/api/v1/patients/me/dashboard")

        assert response.status_code == 200
        body = response.json()
        assert body["nextSession"] is None

    def test_dashboard_picks_first_future_session(self, patient_client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        mock_db.session.count.return_value = 2
        mock_db.session.find_many.return_value = [
            make_session(date=PAST_DATE),
            make_session(date=FUTURE_DATE),
        ]
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE

        response = patient_client.get("/api/v1/patients/me/dashboard")

        assert response.status_code == 200
        body = response.json()
        assert body["nextSession"]["therapistName"] == "Dr. Therapist"
        assert body["nextSession"]["date"] == FUTURE_DATE.isoformat()

    def test_dashboard_next_session_query_orders_by_date_then_time(
        self, patient_client, mock_db
    ):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        mock_db.session.count.return_value = 1
        mock_db.session.find_many.return_value = [make_session()]
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE

        response = patient_client.get("/api/v1/patients/me/dashboard")

        assert response.status_code == 200
        order = mock_db.session.find_many.call_args.kwargs["order"]
        assert order == [{"date": "asc"}, {"time": "asc"}]

    def test_dashboard_no_sessions(self, patient_client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []

        response = patient_client.get("/api/v1/patients/me/dashboard")

        assert response.status_code == 200
        body = response.json()
        assert body["totalSessions"] == 0
        assert body["completedSessions"] == 0
        assert body["upcomingSessions"] == 0
        assert body["nextSession"] is None

    def test_dashboard_generates_referral_code(self, patient_client, mock_db):
        patient_no_ref = MOCK_PATIENT.__class__(
            id=MOCK_PATIENT.id,
            name=MOCK_PATIENT.name,
            email=MOCK_PATIENT.email,
            password=MOCK_PATIENT.password,
            role=MOCK_PATIENT.role,
            city=MOCK_PATIENT.city,
            phone=MOCK_PATIENT.phone,
            specialty=MOCK_PATIENT.specialty,
            status=MOCK_PATIENT.status,
            referralCode=None,
            createdAt=MOCK_PATIENT.createdAt,
            updatedAt=MOCK_PATIENT.updatedAt,
        )

        def find_unique_side_effect(*, where):
            if where.get("id") == patient_no_ref.id:
                return patient_no_ref
            return None

        mock_db.user.find_unique.side_effect = find_unique_side_effect
        mock_db.user.update.return_value = patient_no_ref
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []

        with patch("app.services.patient.generate_referral_code", return_value="SAHA-FRESH123"):
            response = patient_client.get("/api/v1/patients/me/dashboard")

        assert response.status_code == 200
        body = response.json()
        assert body["referralCode"] == "SAHA-FRESH123"
        assert body["referralLink"] == f"{settings.app_public_url}/r/SAHA-FRESH123"
        mock_db.user.update.assert_called_once()

    def test_dashboard_requires_auth(self, client):
        response = client.get("/api/v1/patients/me/dashboard")
        assert response.status_code == 401


class TestPatientReferral:
    def test_referral_success(self, patient_client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT

        response = patient_client.get("/api/v1/patients/me/referral")

        assert response.status_code == 200
        body = response.json()
        assert body["code"] == "SAHA-TEST1234"
        assert body["link"] == f"{settings.app_public_url}/r/SAHA-TEST1234"

    def test_referral_generates_code(self, patient_client, mock_db):
        patient_no_ref = MOCK_PATIENT.__class__(
            id=MOCK_PATIENT.id,
            name=MOCK_PATIENT.name,
            email=MOCK_PATIENT.email,
            password=MOCK_PATIENT.password,
            role=MOCK_PATIENT.role,
            city=MOCK_PATIENT.city,
            phone=MOCK_PATIENT.phone,
            specialty=MOCK_PATIENT.specialty,
            status=MOCK_PATIENT.status,
            referralCode=None,
            createdAt=MOCK_PATIENT.createdAt,
            updatedAt=MOCK_PATIENT.updatedAt,
        )

        def find_unique_side_effect(*, where):
            if where.get("id") == patient_no_ref.id:
                return patient_no_ref
            return None

        mock_db.user.find_unique.side_effect = find_unique_side_effect
        mock_db.user.update.return_value = patient_no_ref

        with patch("app.services.patient.generate_referral_code", return_value="SAHA-NEWCODE"):
            response = patient_client.get("/api/v1/patients/me/referral")

        assert response.status_code == 200
        body = response.json()
        assert body["code"] == "SAHA-NEWCODE"
        assert body["link"] == f"{settings.app_public_url}/r/SAHA-NEWCODE"
        mock_db.user.update.assert_called_once()

    def test_referral_requires_auth(self, client):
        response = client.get("/api/v1/patients/me/referral")
        assert response.status_code == 401


class TestMyPatientsSearch:
    """Therapist "My Patients" search: name, phone (either stored form) and id."""

    def _arrange(self, mock_db, user_id="patient-1"):
        mock_db.therapist.find_unique.return_value = SimpleNamespace(id="therapist-1")
        mock_db.session.find_many.return_value = [
            SimpleNamespace(
                patientId=user_id,
                date=datetime(2024, 6, 15, 10, 30, 0),
                notes="",
                status="COMPLETED",
            )
        ]
        mock_db.user.count.return_value = 1
        mock_db.user.find_many.return_value = [
            SimpleNamespace(
                id=user_id,
                name="Asha Rai",
                phone="9812345678",
                condition="",
                patientProfile=None,
            )
        ]

    def _where(self, therapist_client, mock_db, search):
        self._arrange(mock_db)
        response = therapist_client.get(
            "/api/v1/patients/my-patients", params={"search": search}
        )
        assert response.status_code == 200
        assert mock_db.user.count.await_args.kwargs["where"] == (
            mock_db.user.find_many.await_args.kwargs["where"]
        )
        return mock_db.user.find_many.await_args.kwargs["where"], response

    def test_phone_search_finds_the_patient(self, therapist_client, mock_db):
        where, response = self._where(therapist_client, mock_db, "9812345678")

        assert where["id"] == {"in": ["patient-1"]}
        assert {"phone": {"contains": "9812345678"}} in where["OR"]
        assert {"phoneE164": {"contains": "9812345678"}} in where["OR"]
        assert [p["id"] for p in response.json()["patients"]] == ["patient-1"]

    def test_name_clause_is_kept(self, therapist_client, mock_db):
        where, _ = self._where(therapist_client, mock_db, "asha")

        assert {"name": {"contains": "asha", "mode": "insensitive"}} in where["OR"]
        assert {"id": {"contains": "asha", "mode": "insensitive"}} in where["OR"]

    def test_text_search_adds_no_digit_clauses(self, therapist_client, mock_db):
        where, _ = self._where(therapist_client, mock_db, "asha")

        assert all(
            "phone" not in clause and "phoneE164" not in clause
            for clause in where["OR"]
        )

    def test_formatted_number_is_reduced_to_digits(self, therapist_client, mock_db):
        where, _ = self._where(therapist_client, mock_db, "+977 981-234 5678")

        assert {"phone": {"contains": "9779812345678"}} in where["OR"]
        assert {"phone": {"contains": "9812345678"}} in where["OR"]
        assert {"phoneE164": {"contains": "9779812345678"}} in where["OR"]

    def test_partial_number_matches_by_substring(self, therapist_client, mock_db):
        where, _ = self._where(therapist_client, mock_db, "98123")

        assert {"phone": {"contains": "98123"}} in where["OR"]
        assert {"phoneE164": {"contains": "98123"}} in where["OR"]

    def test_search_by_id_substring(self, therapist_client, mock_db):
        where, _ = self._where(therapist_client, mock_db, "cm1abc")

        assert {"id": {"contains": "cm1abc", "mode": "insensitive"}} in where["OR"]

    def test_search_does_not_look_at_email(self, therapist_client, mock_db):
        where, _ = self._where(therapist_client, mock_db, "asha@example.com")

        assert all("email" not in clause for clause in where["OR"])

    def test_search_and_condition_are_both_required(self, therapist_client, mock_db):
        self._arrange(mock_db)

        therapist_client.get(
            "/api/v1/patients/my-patients",
            params={"search": "9812345678", "condition": "Back pain"},
        )

        where = mock_db.user.find_many.await_args.kwargs["where"]
        assert where["id"] == {"in": ["patient-1"]}
        assert {"OR": mock_filter_or(where)} in where["AND"]
        assert {"condition": {"equals": "Back pain", "mode": "insensitive"}} in where["AND"]

    def test_no_search_keeps_the_plain_filter(self, therapist_client, mock_db):
        self._arrange(mock_db)

        therapist_client.get("/api/v1/patients/my-patients")

        assert mock_db.user.find_many.await_args.kwargs["where"] == {
            "id": {"in": ["patient-1"]}
        }


def mock_filter_or(where):
    return next(f["OR"] for f in where["AND"] if "OR" in f)
