"""Every route that writes a phone number stores the normalised form, drops the
verification when the number changes, and answers 422 for a bad number."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from app import get_current_user, get_current_user_lenient
from app.models.patient import FamilyMemberCreate
from app.services.auth import hash_password
from app.services.onboarding import save_onboarding_progress
from app.services.phone import INVALID_PHONE_MESSAGE
from app.services.therapist import update_therapist_profile
from app.services.therapist_application import update_therapist_application

from .conftest import MOCK_ADMIN, MOCK_PATIENT, MOCK_THERAPIST_USER
from .otp_fakes import otp_row

NOW = datetime.now(UTC)
VERIFIED_AT = datetime(2026, 11, 1, 9, 0)

NATIONAL = "9841234567"
E164 = "+9779841234567"
MESSY = "+977 984-123 4567"
CHANGED = {"phone": NATIONAL, "phoneE164": E164, "phoneVerifiedAt": None}


def _user(base=MOCK_PATIENT, **overrides):
    fields = {
        **vars(base),
        "condition": None,
        "gender": None,
        "phoneE164": "+9779800000001",
        "phoneVerifiedAt": VERIFIED_AT,
    }
    return SimpleNamespace(**{**fields, **overrides})


def _signup_body(**extra):
    return {
        "name": "New User",
        "email": "new@test.com",
        "password": "Secret123!",
        "role": "PATIENT",
        **extra,
    }


class TestSignup:
    @patch("app.routers.auth.create_access_token", return_value="mock-token")
    def test_patient_signup_stores_normalised_phone_and_copies_it_to_the_profile(
        self, _token, client, mock_db
    ):
        created = _user(phone=NATIONAL, phoneE164=E164, phoneVerifiedAt=None)
        mock_db.user.find_unique.side_effect = [None, created]
        mock_db.user.create.return_value = created
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.emailverification.find_first.return_value = otp_row(
            email="new@test.com", purpose="signup", used=True, verifiedAt=NOW
        )

        response = client.post("/api/v1/auth/signup", json=_signup_body(phone=MESSY))

        assert response.status_code == 201
        data = mock_db.user.create.call_args.kwargs["data"]
        assert (data["phone"], data["phoneE164"]) == (NATIONAL, E164)
        assert "phoneVerifiedAt" not in data
        profile = mock_db.patientprofile.create.call_args.kwargs["data"]
        assert profile["phone"] == NATIONAL

    @patch("app.routers.auth.create_access_token", return_value="mock-token")
    def test_signup_without_phone_still_works(self, _token, client, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = _user(phone=None, phoneE164=None, phoneVerifiedAt=None)
        mock_db.emailverification.find_first.return_value = otp_row(
            email="new@test.com", purpose="signup", used=True, verifiedAt=NOW
        )

        response = client.post("/api/v1/auth/signup", json=_signup_body())

        assert response.status_code == 201
        data = mock_db.user.create.call_args.kwargs["data"]
        assert data["phone"] is None and data["phoneE164"] is None

    @pytest.mark.parametrize("bad", ["01-4123456", "12345", "+919841234567", "abc"])
    def test_signup_rejects_invalid_phone_before_anything_is_written(self, bad, client, mock_db):
        mock_db.user.find_unique.return_value = None

        response = client.post("/api/v1/auth/signup", json=_signup_body(phone=bad))

        assert response.status_code == 422
        assert response.json()["detail"] == INVALID_PHONE_MESSAGE
        mock_db.user.create.assert_not_awaited()
        mock_db.emailverification.update_many.assert_not_awaited()

    @patch("app.routers.auth.send_application_received_email", new_callable=AsyncMock)
    def test_therapist_signup_stores_normalised_phone_on_user_and_verification(
        self, _email, client, mock_db
    ):
        created = _user(
            MOCK_THERAPIST_USER, status="PENDING", phone=NATIONAL, phoneE164=E164, phoneVerifiedAt=None
        )
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = created
        mock_db.therapist.create.return_value = SimpleNamespace(id="t1")
        mock_db.emailverification.find_first.return_value = otp_row(
            email="new@test.com", purpose="signup", used=True, verifiedAt=NOW
        )

        response = client.post(
            "/api/v1/auth/signup",
            json=_signup_body(
                role="THERAPIST",
                phone=MESSY,
                city="Kathmandu",
                documents=[
                    {"documentType": "Practice license", "url": "/u/1"},
                    {"documentType": "Certification", "url": "/u/2"},
                ],
            ),
        )

        assert response.status_code == 201
        data = mock_db.user.create.call_args.kwargs["data"]
        assert (data["phone"], data["phoneE164"]) == (NATIONAL, E164)
        assert mock_db.verification.create.call_args.kwargs["data"]["phone"] == NATIONAL


class TestUpdateMe:
    def test_changing_phone_normalises_clears_verification_and_mirrors_the_profile(
        self, patient_client, mock_db
    ):
        mock_db.user.find_unique.return_value = _user()
        mock_db.user.update.return_value = _user(phone=NATIONAL, phoneE164=E164, phoneVerifiedAt=None)

        response = patient_client.put("/api/v1/auth/me", json={"phone": MESSY})

        assert response.status_code == 200
        body = response.json()
        assert body["phone"] == NATIONAL
        assert body["phoneVerified"] is False
        mock_db.user.update.assert_awaited_once_with(where={"id": "patient-1"}, data=CHANGED)
        mock_db.patientprofile.update_many.assert_awaited_once_with(
            where={"userId": "patient-1"}, data={"phone": NATIONAL}
        )

    def test_resending_the_same_number_keeps_it_verified(self, patient_client, mock_db):
        verified = _user(phone=NATIONAL, phoneE164=E164)
        mock_db.user.find_unique.return_value = verified

        response = patient_client.put("/api/v1/auth/me", json={"phone": "984 123 4567"})

        assert response.status_code == 200
        assert response.json()["phoneVerified"] is True
        mock_db.user.update.assert_not_awaited()

    def test_name_only_update_does_not_touch_the_phone(self, patient_client, mock_db):
        mock_db.user.update.return_value = _user(name="Renamed")

        response = patient_client.put("/api/v1/auth/me", json={"name": "Renamed"})

        assert response.status_code == 200
        mock_db.user.update.assert_awaited_once_with(
            where={"id": "patient-1"}, data={"name": "Renamed"}
        )
        mock_db.patientprofile.update_many.assert_not_awaited()

    def test_name_and_phone_together(self, patient_client, mock_db):
        mock_db.user.find_unique.return_value = _user()
        mock_db.user.update.return_value = _user(phone=NATIONAL, phoneE164=E164, phoneVerifiedAt=None)

        response = patient_client.put("/api/v1/auth/me", json={"name": "Renamed", "phone": NATIONAL})

        assert response.status_code == 200
        calls = [c.kwargs["data"] for c in mock_db.user.update.await_args_list]
        assert calls == [{"name": "Renamed"}, CHANGED]

    def test_empty_phone_clears_it(self, patient_client, mock_db):
        mock_db.user.find_unique.return_value = _user()
        mock_db.user.update.return_value = _user(phone=None, phoneE164=None, phoneVerifiedAt=None)

        response = patient_client.put("/api/v1/auth/me", json={"phone": ""})

        assert response.status_code == 200
        mock_db.user.update.assert_awaited_once_with(
            where={"id": "patient-1"},
            data={"phone": None, "phoneE164": None, "phoneVerifiedAt": None},
        )
        mock_db.patientprofile.update_many.assert_awaited_once_with(
            where={"userId": "patient-1"}, data={"phone": ""}
        )

    @pytest.mark.parametrize("bad", ["01-4123456", "98412345", "9541234567", "x"])
    def test_invalid_phone_is_422(self, bad, patient_client, mock_db):
        response = patient_client.put("/api/v1/auth/me", json={"phone": bad})

        assert response.status_code == 422
        assert response.json()["detail"] == INVALID_PHONE_MESSAGE
        mock_db.user.update.assert_not_awaited()

    def test_phone_verified_cannot_be_written(self, patient_client, mock_db):
        mock_db.user.update.return_value = _user(name="Renamed")

        patient_client.put(
            "/api/v1/auth/me",
            json={"name": "Renamed", "phoneVerified": True, "phoneVerifiedAt": "2026-11-01T00:00:00"},
        )

        mock_db.user.update.assert_awaited_once_with(
            where={"id": "patient-1"}, data={"name": "Renamed"}
        )


class TestUserResponse:
    def test_me_reports_phone_verified(self, patient_client, mock_db):
        patient_client.app.dependency_overrides[get_current_user_lenient] = lambda: _user()

        response = patient_client.get("/api/v1/auth/me")

        assert response.status_code == 200
        assert response.json()["phoneVerified"] is True
        assert "phoneVerifiedAt" not in response.json()

    def test_me_reports_unverified(self, patient_client):
        patient_client.app.dependency_overrides[get_current_user_lenient] = (
            lambda: _user(phoneVerifiedAt=None)
        )

        response = patient_client.get("/api/v1/auth/me")

        assert response.json()["phoneVerified"] is False

    def test_login_response_has_phone_verified(self, client, mock_db):
        mock_db.user.find_unique.return_value = _user(
            password=hash_password("Secret123!"), phoneVerifiedAt=VERIFIED_AT
        )

        response = client.post(
            "/api/v1/auth/login", json={"email": "patient@test.com", "password": "Secret123!"}
        )

        assert response.status_code == 200
        assert response.json()["user"]["phoneVerified"] is True


class TestPatientProfile:
    def _profile(self, phone):
        return SimpleNamespace(
            id="pp1",
            userId="patient-1",
            name="Test Patient",
            phone=phone,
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

    def test_profile_returns_the_user_phone_not_a_stale_copy(self, patient_client, mock_db):
        mock_db.patientprofile.find_unique.return_value = self._profile("9800000009")
        mock_db.user.find_unique.return_value = _user(phone=NATIONAL, phoneE164=E164)

        response = patient_client.get("/api/v1/patients/me/profile")

        assert response.status_code == 200
        assert response.json()["phone"] == NATIONAL

    def test_profile_falls_back_to_its_own_phone_when_the_user_has_none(self, patient_client, mock_db):
        mock_db.patientprofile.find_unique.return_value = self._profile("9800000009")
        mock_db.user.find_unique.return_value = _user(phone=None, phoneE164=None)

        response = patient_client.get("/api/v1/patients/me/profile")

        assert response.json()["phone"] == "9800000009"

    def test_profile_created_from_the_user_copies_the_user_phone(self, patient_client, mock_db):
        user = _user(phone=NATIONAL, phoneE164=E164)
        patient_client.app.dependency_overrides[get_current_user] = lambda: user
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.user.find_unique.return_value = user
        mock_db.patientprofile.create.return_value = self._profile(NATIONAL)

        response = patient_client.get("/api/v1/patients/me/profile")

        assert response.status_code == 200
        assert mock_db.patientprofile.create.call_args.kwargs["data"]["phone"] == NATIONAL


class TestOnboarding:
    def test_progress_saves_phone_through_the_user(self, patient_client, mock_db):
        mock_db.patientprofile.find_unique.return_value = SimpleNamespace(userId="patient-1")
        mock_db.user.find_unique.return_value = _user()
        mock_db.user.update.return_value = _user(phone=NATIONAL, phoneE164=E164, phoneVerifiedAt=None)

        response = patient_client.post(
            "/api/v1/patients/me/onboarding/progress",
            json={"step": "contact", "phone": MESSY, "city": "Pokhara"},
        )

        assert response.status_code == 200
        mock_db.user.update.assert_awaited_once_with(where={"id": "patient-1"}, data=CHANGED)
        profile_update = mock_db.patientprofile.update.call_args.kwargs["data"]
        assert "phone" not in profile_update
        assert profile_update["city"] == "Pokhara"
        mock_db.patientprofile.update_many.assert_awaited_once_with(
            where={"userId": "patient-1"}, data={"phone": NATIONAL}
        )

    def test_progress_creates_the_profile_with_the_normalised_phone(self, patient_client, mock_db):
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.user.find_unique.return_value = _user()
        mock_db.user.update.return_value = _user(phone=NATIONAL, phoneE164=E164, phoneVerifiedAt=None)

        response = patient_client.post(
            "/api/v1/patients/me/onboarding/progress", json={"step": "contact", "phone": MESSY}
        )

        assert response.status_code == 200
        assert mock_db.patientprofile.create.call_args.kwargs["data"]["phone"] == NATIONAL

    def test_progress_with_blank_phone_leaves_the_phone_alone(self, patient_client, mock_db):
        mock_db.patientprofile.find_unique.return_value = SimpleNamespace(userId="patient-1")

        response = patient_client.post(
            "/api/v1/patients/me/onboarding/progress",
            json={"step": "personal", "phone": "", "city": "Pokhara"},
        )

        assert response.status_code == 200
        mock_db.user.update.assert_not_awaited()
        mock_db.patientprofile.update_many.assert_not_awaited()
        assert "phone" not in mock_db.patientprofile.update.call_args.kwargs["data"]

    def test_progress_invalid_phone_is_422_and_nothing_is_written(self, patient_client, mock_db):
        response = patient_client.post(
            "/api/v1/patients/me/onboarding/progress",
            json={"step": "contact", "phone": "01-4123456", "password": "Secret123!"},
        )

        assert response.status_code == 422
        assert response.json()["detail"] == INVALID_PHONE_MESSAGE
        mock_db.user.update.assert_not_awaited()
        mock_db.patientprofile.update.assert_not_awaited()
        mock_db.patientprofile.create.assert_not_awaited()

    def test_complete_onboarding_invalid_phone_is_422(self, patient_client, mock_db):
        response = patient_client.post(
            "/api/v1/patients/me/onboarding", json={"name": "A", "phone": "12345"}
        )

        assert response.status_code == 422
        assert response.json()["detail"] == INVALID_PHONE_MESSAGE

    async def test_service_progress_without_phone_does_not_call_the_helper(self, mock_db):
        mock_db.patientprofile.find_unique.return_value = SimpleNamespace(userId="u1")

        await save_onboarding_progress(mock_db, "u1", "personal", {"city": "Pokhara"})

        mock_db.user.update.assert_not_awaited()


class TestAdminEdits:
    def test_admin_patient_edit_goes_through_the_helper(self, admin_client, mock_db):
        patient = _user(role="PATIENT", createdAt=NOW)
        mock_db.user.find_unique.return_value = patient
        mock_db.user.update.return_value = _user(
            createdAt=NOW, phone=NATIONAL, phoneE164=E164, phoneVerifiedAt=None
        )
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.session.find_many.return_value = []

        response = admin_client.put("/api/v1/admin/patients/patient-1", json={"phone": MESSY})

        assert response.status_code == 200
        mock_db.user.update.assert_awaited_once_with(where={"id": "patient-1"}, data=CHANGED)
        mock_db.patientprofile.update_many.assert_awaited_once_with(
            where={"userId": "patient-1"}, data={"phone": NATIONAL}
        )

    def test_admin_patient_edit_invalid_phone_is_422(self, admin_client, mock_db):
        response = admin_client.put("/api/v1/admin/patients/patient-1", json={"phone": "123"})

        assert response.status_code == 422
        assert response.json()["detail"] == INVALID_PHONE_MESSAGE
        mock_db.user.update.assert_not_awaited()

    def test_admin_therapist_edit_goes_through_the_helper(self, admin_client, mock_db):
        therapist = SimpleNamespace(
            id="therapist-1", userId="therapist-user-1", name="Dr", specialty="P", city="K",
            gender="Male", rating=4.5, price=1500.0, experience=5, bio="", mediaUrls=None,
            listingType="BOOKABLE", clinicId=None, latitude=None, longitude=None,
            serviceRadiusKm=None,
        )
        user = _user(MOCK_THERAPIST_USER, createdAt=NOW)
        mock_db.therapist.find_unique.return_value = therapist
        mock_db.user.find_unique.return_value = user
        mock_db.user.update.return_value = user
        mock_db.session.count.return_value = 0

        response = admin_client.put(
            "/api/v1/admin/therapists/therapist-1", json={"phone": MESSY}
        )

        assert response.status_code == 200
        mock_db.user.update.assert_awaited_once_with(
            where={"id": "therapist-user-1"}, data=CHANGED
        )

    def test_admin_therapist_edit_invalid_phone_is_422(self, admin_client, mock_db):
        response = admin_client.put("/api/v1/admin/therapists/therapist-1", json={"phone": "123"})

        assert response.status_code == 422
        assert response.json()["detail"] == INVALID_PHONE_MESSAGE
        mock_db.user.update.assert_not_awaited()

    def test_admin_create_therapist_stores_normalised_phone(self, admin_client, mock_db):
        created = _user(MOCK_THERAPIST_USER, phone=NATIONAL, phoneE164=E164, phoneVerifiedAt=None)
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = created
        mock_db.therapist.create.return_value = SimpleNamespace(
            id="t1", name="Dr", city="K", specialty="P", gender="Male", price=1.0,
            experience=1, bio="", createdAt=NOW, updatedAt=NOW,
        )

        response = admin_client.post(
            "/api/v1/admin/therapists",
            json={
                "name": "Dr", "email": "dr@test.com", "password": "Secret123!", "phone": MESSY,
                "city": "K", "specialty": "P", "gender": "Male", "price": 1.0, "experience": 1,
                "citizenshipNumber": "123",
            },
        )

        assert response.status_code == 201
        data = mock_db.user.create.call_args.kwargs["data"]
        assert (data["phone"], data["phoneE164"]) == (NATIONAL, E164)
        assert mock_db.verification.create.call_args.kwargs["data"]["phone"] == NATIONAL

    def test_admin_create_therapist_invalid_phone_is_422(self, admin_client, mock_db):
        response = admin_client.post(
            "/api/v1/admin/therapists",
            json={
                "name": "Dr", "email": "dr@test.com", "password": "Secret123!", "phone": "123",
                "city": "K", "specialty": "P", "gender": "Male", "price": 1.0, "experience": 1,
            },
        )

        assert response.status_code == 422
        assert response.json()["detail"] == INVALID_PHONE_MESSAGE
        mock_db.user.create.assert_not_awaited()


class TestAdminInvite:
    def test_invite_stores_normalised_phone(self, admin_client, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = _user(MOCK_ADMIN, phone=NATIONAL, phoneE164=E164)

        response = admin_client.post(
            "/api/v1/admin/team/invite",
            json={"email": "ops@test.com", "name": "Ops", "phone": MESSY},
        )

        assert response.status_code == 200
        data = mock_db.user.create.call_args.kwargs["data"]
        assert (data["phone"], data["phoneE164"]) == (NATIONAL, E164)

    def test_invite_invalid_phone_is_422(self, admin_client, mock_db):
        mock_db.user.find_unique.return_value = None

        response = admin_client.post(
            "/api/v1/admin/team/invite", json={"email": "ops@test.com", "phone": "123"}
        )

        assert response.status_code == 422
        assert response.json()["detail"] == INVALID_PHONE_MESSAGE
        mock_db.user.create.assert_not_awaited()


class TestTherapistWriters:
    def test_therapist_profile_update_goes_through_the_helper(self, therapist_client, mock_db):
        user = _user(MOCK_THERAPIST_USER, phoneE164="+9779800000002")
        mock_db.user.find_unique.return_value = user
        mock_db.user.update.return_value = user
        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            id="t1", userId="therapist-user-1", name="Dr", specialty="P", city="K",
            gender="Male", price=1.0, experience=1, bio="", mediaUrls=None, licenseNumber=None,
            listingType="BOOKABLE", latitude=None, longitude=None, serviceRadiusKm=None,
        )
        mock_db.verification.find_many.return_value = []

        response = therapist_client.put("/api/v1/therapists/me/profile", json={"phone": MESSY})

        assert response.status_code == 200
        mock_db.user.update.assert_awaited_once_with(
            where={"id": "therapist-user-1"}, data=CHANGED
        )

    def test_therapist_profile_update_invalid_phone_is_422(self, therapist_client, mock_db):
        response = therapist_client.put("/api/v1/therapists/me/profile", json={"phone": "123"})

        assert response.status_code == 422
        assert response.json()["detail"] == INVALID_PHONE_MESSAGE
        mock_db.user.update.assert_not_awaited()

    async def test_therapist_profile_service_keeps_other_user_fields_in_their_own_write(self, mock_db):
        user = _user(MOCK_THERAPIST_USER)
        mock_db.user.find_unique.return_value = user
        mock_db.user.update.return_value = user
        mock_db.therapist.find_unique.return_value = None

        await update_therapist_profile(mock_db, "therapist-user-1", {"city": "Pokhara", "phone": NATIONAL})

        calls = [c.kwargs["data"] for c in mock_db.user.update.await_args_list]
        assert calls[0] == {"city": "Pokhara"}
        assert calls[1] == CHANGED

    async def test_application_update_goes_through_the_helper(self, mock_db):
        user = _user(MOCK_THERAPIST_USER)
        mock_db.therapist.find_unique.return_value = SimpleNamespace(id="t1")
        mock_db.user.find_unique.return_value = user
        mock_db.user.update.return_value = user

        result = await update_therapist_application(
            mock_db, "therapist-user-1", {"personal": {"phone": MESSY}}
        )

        assert result == {"success": True}
        mock_db.user.update.assert_awaited_once_with(
            where={"id": "therapist-user-1"}, data=CHANGED
        )

    async def test_application_update_invalid_phone_changes_nothing(self, mock_db):
        mock_db.therapist.find_unique.return_value = SimpleNamespace(id="t1")

        with pytest.raises(Exception) as exc:
            await update_therapist_application(
                mock_db, "therapist-user-1", {"personal": {"phone": "123", "name": "X"}}
            )

        assert exc.value.detail == INVALID_PHONE_MESSAGE
        mock_db.therapist.update.assert_not_awaited()
        mock_db.user.update.assert_not_awaited()

    async def test_application_update_without_phone_leaves_it(self, mock_db):
        mock_db.therapist.find_unique.return_value = SimpleNamespace(id="t1")

        await update_therapist_application(mock_db, "therapist-user-1", {"personal": {"name": "X"}})

        mock_db.user.update.assert_not_awaited()


class TestFamilyMemberPhone:
    def test_explicit_null_phone_is_accepted(self):
        member = FamilyMemberCreate(name="Asha", relationship="Mother", phone=None)

        assert member.phone is None

    def test_own_rules_still_apply(self):
        with pytest.raises(ValidationError):
            FamilyMemberCreate(name="Asha", relationship="Mother", phone="12345")
        assert FamilyMemberCreate(name="Asha", relationship="Mother", phone="9801234567").phone == "9801234567"
