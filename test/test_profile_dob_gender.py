"""SCRUM-90: patients and therapists can correct their own date of birth and
gender; therapists get `dob` and `email` back on their profile."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.clock import nepal_today

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_PROFILE, MOCK_THERAPIST_USER, NOW

PATIENT_URL = "/api/v1/patients/me/profile"
PATIENT_USER = SimpleNamespace(**vars(MOCK_PATIENT), condition=None)
THERAPIST_URL = "/api/v1/therapists/me/profile"


def patient_profile(**over):
    fields = dict(
        id="pp-1",
        userId="patient-1",
        name="Test Patient",
        phone="9800000001",
        city="Kathmandu",
        photo=None,
        address=None,
        history=None,
        dob=None,
        gender="Any",
        emergencyName=None,
        emergencyRelation=None,
        emergencyPhone=None,
        notifEmail=True,
        notifSms=False,
        createdAt=NOW,
        updatedAt=NOW,
    )
    fields.update(over)
    return SimpleNamespace(**fields)


def therapist_row(**over):
    fields = dict(
        id="therapist-1",
        userId="therapist-user-1",
        name="Dr. Therapist",
        city="Kathmandu",
        specialty="Physiotherapy",
        gender="Male",
        licenseNumber="NMC-1",
        price=1500.0,
        experience=5,
        bio="Bio",
        mediaUrls=None,
        listingType="BOOKABLE",
        latitude=None,
        longitude=None,
        serviceRadiusKm=None,
    )
    fields.update(over)
    return SimpleNamespace(**fields)


def therapist_user(**over):
    fields = {**vars(MOCK_THERAPIST_USER), "dob": None}
    fields.update(over)
    return SimpleNamespace(**fields)


@pytest.fixture
def patient_db(mock_db):
    """upsert_patient_profile finds the profile, updates it, and the router
    reloads the user; the update call is what the tests inspect."""
    mock_db.patientprofile.find_unique.return_value = patient_profile()
    mock_db.patientprofile.update.side_effect = lambda **kw: patient_profile(
        **kw["data"]
    )
    mock_db.user.find_unique.return_value = PATIENT_USER
    return mock_db


class TestPatientDobAndGender:
    def test_dob_and_gender_are_saved_and_returned(self, patient_client, patient_db):
        response = patient_client.put(
            PATIENT_URL,
            json={"name": "Test Patient", "dob": "1990-05-17", "gender": "Female"},
        )

        assert response.status_code == 200
        saved = patient_db.patientprofile.update.await_args.kwargs["data"]
        assert saved["dob"] == datetime(1990, 5, 17)
        assert saved["gender"] == "Female"
        body = response.json()
        # The patient endpoint has always serialised dob as an ISO datetime.
        assert body["dob"].startswith("1990-05-17")
        assert body["gender"] == "Female"
        assert body["age"] is not None

    def test_gender_is_stored_in_its_canonical_spelling(self, patient_client, patient_db):
        patient_client.put(
            PATIENT_URL, json={"name": "Test Patient", "gender": "  prefer NOT to say "}
        )

        saved = patient_db.patientprofile.update.await_args.kwargs["data"]
        assert saved["gender"] == "Prefer not to say"

    def test_old_clients_that_omit_both_keep_working(self, patient_client, patient_db):
        patient_db.patientprofile.find_unique.return_value = patient_profile(
            dob=datetime(1985, 1, 2), gender="Male"
        )

        response = patient_client.put(
            PATIENT_URL, json={"name": "Test Patient", "city": "Pokhara"}
        )

        assert response.status_code == 200
        saved = patient_db.patientprofile.update.await_args.kwargs["data"]
        assert "dob" not in saved and "gender" not in saved

    def test_a_first_profile_is_created_with_them(self, patient_client, mock_db):
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.patientprofile.create.side_effect = lambda **kw: patient_profile(
            **kw["data"]
        )
        mock_db.user.find_unique.return_value = PATIENT_USER

        response = patient_client.put(
            PATIENT_URL,
            json={"name": "Test Patient", "dob": "2000-02-29", "gender": "Male"},
        )

        assert response.status_code == 200
        created = mock_db.patientprofile.create.await_args.kwargs["data"]
        assert created["dob"] == datetime(2000, 2, 29)
        assert created["gender"] == "Male"

    @pytest.mark.parametrize("gender", ["Robot", "", "M", 7])
    def test_invalid_gender_is_422(self, gender, patient_client, patient_db):
        response = patient_client.put(
            PATIENT_URL, json={"name": "Test Patient", "gender": gender}
        )

        assert response.status_code == 422
        patient_db.patientprofile.update.assert_not_awaited()

    def test_future_dob_is_422(self, patient_client, patient_db):
        tomorrow = (nepal_today() + timedelta(days=1)).isoformat()

        response = patient_client.put(
            PATIENT_URL, json={"name": "Test Patient", "dob": tomorrow}
        )

        assert response.status_code == 422
        assert "future" in response.text
        patient_db.patientprofile.update.assert_not_awaited()

    def test_today_is_a_valid_dob(self, patient_client, patient_db):
        response = patient_client.put(
            PATIENT_URL,
            json={"name": "Test Patient", "dob": nepal_today().isoformat()},
        )

        assert response.status_code == 200

    @pytest.mark.parametrize(
        "dob", ["17/05/1990", "1990-5-17", "1990-13-01", "1990-02-30", "yesterday", "19900517"]
    )
    def test_malformed_dob_is_422(self, dob, patient_client, patient_db):
        response = patient_client.put(
            PATIENT_URL, json={"name": "Test Patient", "dob": dob}
        )

        assert response.status_code == 422
        patient_db.patientprofile.update.assert_not_awaited()

    def test_dob_before_1900_is_422(self, patient_client, patient_db):
        response = patient_client.put(
            PATIENT_URL, json={"name": "Test Patient", "dob": "1899-12-31"}
        )

        assert response.status_code == 422
        assert "1900" in response.text

    def test_1900_01_01_is_the_earliest_allowed(self, patient_client, patient_db):
        response = patient_client.put(
            PATIENT_URL, json={"name": "Test Patient", "dob": "1900-01-01"}
        )

        assert response.status_code == 200

    def test_phone_and_email_stay_out_of_the_model(self, patient_client, patient_db):
        patient_client.put(
            PATIENT_URL,
            json={"name": "Test Patient", "email": "x@y.com", "phone": "9811111111"},
        )

        saved = patient_db.patientprofile.update.await_args.kwargs["data"]
        assert "email" not in saved and "phone" not in saved


class TestTherapistDobAndGender:
    @pytest.fixture
    def db(self, mock_db):
        state = {"user": therapist_user(), "row": therapist_row()}
        mock_db.user.find_unique.side_effect = lambda **kw: state["user"]
        mock_db.therapist.find_unique.side_effect = lambda **kw: state["row"]
        mock_db.verification.find_many.return_value = []

        async def update_user(**kw):
            state["user"] = therapist_user(**{**vars(state["user"]), **kw["data"]})
            return state["user"]

        async def update_therapist(**kw):
            state["row"] = therapist_row(**{**vars(state["row"]), **kw["data"]})
            return state["row"]

        mock_db.user.update.side_effect = update_user
        mock_db.therapist.update.side_effect = update_therapist
        return mock_db

    def test_profile_returns_email_and_null_dob_by_default(self, therapist_client, db):
        response = therapist_client.get(THERAPIST_URL)

        assert response.status_code == 200
        body = response.json()
        assert body["email"] == "therapist@test.com"
        assert body["dob"] is None
        assert body["gender"] == "Male"

    def test_dob_is_saved_on_the_user_and_returned(self, therapist_client, db):
        response = therapist_client.put(THERAPIST_URL, json={"dob": "1988-03-04"})

        assert response.status_code == 200
        assert db.user.update.await_args.kwargs["data"]["dob"] == datetime(1988, 3, 4)
        assert response.json()["dob"] == "1988-03-04"

    def test_gender_and_dob_together(self, therapist_client, db):
        response = therapist_client.put(
            THERAPIST_URL, json={"gender": "Female", "dob": "1991-12-25"}
        )

        assert response.status_code == 200
        assert db.therapist.update.await_args.kwargs["data"]["gender"] == "Female"
        body = response.json()
        assert body["gender"] == "Female"
        assert body["dob"] == "1991-12-25"

    def test_omitting_dob_leaves_it_alone(self, therapist_client, db):
        therapist_client.put(THERAPIST_URL, json={"bio": "New bio"})

        assert all("dob" not in c.kwargs["data"] for c in db.user.update.await_args_list)

    @pytest.mark.parametrize("dob", ["1990/05/17", "1990-02-30", "1899-01-01", "2999-01-01"])
    def test_bad_dob_is_422(self, dob, therapist_client, db):
        response = therapist_client.put(THERAPIST_URL, json={"dob": dob})

        assert response.status_code == 422
        db.user.update.assert_not_awaited()

    def test_me_returns_email_and_dob_too(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        owner = therapist_user(dob=datetime(1988, 3, 4))
        from app import get_current_user, get_current_user_lenient
        from .conftest import _test_app

        _test_app.dependency_overrides[get_current_user] = lambda: owner
        _test_app.dependency_overrides[get_current_user_lenient] = lambda: owner

        response = therapist_client.get("/api/v1/therapists/me")

        assert response.status_code == 200
        assert response.json()["email"] == "therapist@test.com"
        assert response.json()["dob"] == "1988-03-04"

    def test_the_public_profile_never_carries_them(self, client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.user.find_unique.return_value = MOCK_THERAPIST_USER

        response = client.get("/api/v1/therapists/therapist-1")

        assert response.status_code == 200
        assert "email" not in response.json()
        assert "dob" not in response.json()
