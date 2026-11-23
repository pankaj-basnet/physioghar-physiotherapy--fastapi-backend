from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_USER, THERAPIST_SIGNUP_REQUIRED

SIGNUP_DATA = {
    "name": "New User",
    "email": "new@test.com",
    "password": "Secret123!",
    "role": "PATIENT",
}

NOW = datetime.now(timezone.utc)


def _verified_otp():
    return SimpleNamespace(
        id="otp-1", email="new@test.com", code="123456", purpose="signup",
        used=True, attempts=0, createdAt=NOW,
        # From now, not from import time: a full run outlasts five minutes.
        expiresAt=datetime.now(timezone.utc) + timedelta(minutes=5),
    )


class TestPatientSignupProfile:
    """The patient app reads date of birth and gender from PatientProfile, so
    signup has to write them there (User.dob/gender are not what it reads)."""

    URL = "/api/v1/auth/signup"

    def _post(self, client, mock_db, **extra):
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = MOCK_PATIENT
        mock_db.emailverification.find_first.return_value = _verified_otp()
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.patientprofile.create.return_value = SimpleNamespace(id="profile-1")
        with patch("app.routers.auth.create_access_token", return_value="mock-token"):
            return client.post(self.URL, json={**SIGNUP_DATA, **extra})

    def test_dob_and_gender_are_written_to_the_patient_profile(self, client, mock_db):
        response = self._post(client, mock_db, dob="1990-05-17", gender="Female")

        assert response.status_code == 201
        mock_db.patientprofile.create.assert_awaited_once()
        data = mock_db.patientprofile.create.await_args.kwargs["data"]
        assert data["userId"] == MOCK_PATIENT.id
        assert data["gender"] == "Female"
        assert data["dob"] == datetime(1990, 5, 17)

    def test_missing_gender_defaults_to_any_and_missing_dob_is_not_written(
        self, client, mock_db
    ):
        response = self._post(client, mock_db)

        assert response.status_code == 201
        data = mock_db.patientprofile.create.await_args.kwargs["data"]
        assert data["gender"] == "Any"
        assert "dob" not in data

    def test_malformed_dob_is_rejected(self, client, mock_db):
        response = self._post(client, mock_db, dob="17/05/1990", gender="Male")

        assert response.status_code == 400
        assert "dob" in response.text
        mock_db.patientprofile.create.assert_not_awaited()

    def test_therapist_signup_does_not_create_a_patient_profile(self, client, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = MOCK_THERAPIST_USER
        mock_db.emailverification.find_first.return_value = _verified_otp()
        mock_db.therapist.create.return_value = SimpleNamespace(id="therapist-1")

        response = client.post(
            self.URL,
            json={
                **SIGNUP_DATA,
                **THERAPIST_SIGNUP_REQUIRED,
                "role": "THERAPIST",
                "dob": "1990-05-17",
                "gender": "Male",
            },
        )

        assert response.status_code == 201
        mock_db.patientprofile.create.assert_not_awaited()
