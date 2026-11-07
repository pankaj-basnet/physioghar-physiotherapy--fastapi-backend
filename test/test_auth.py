import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from prisma.enums import Role

from app.config import settings
from app.deps import get_current_user
from app.services.auth import create_access_token
from app.services.otp import claim_key, create_otp, verify_otp

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_USER
from .otp_fakes import FakeOtpTable, otp_row

SIGNUP_DATA = {
    "name": "New User",
    "email": "new@test.com",
    "password": "Secret123!",
    "role": "PATIENT",
}

LOGIN_DATA = {"email": "patient@test.com", "password": "secret123"}

NOW = datetime.now(timezone.utc)


class TestSendOtp:
    @patch(
        "app.routers.auth.create_otp",
        new_callable=AsyncMock,
        return_value={
            "created": True,
            "resend_after": 120,
            "to": "new@test.com",
            "name": "Test",
            "code": "123456",
            "purpose": "signup",
        },
    )
    @patch("app.routers.auth.send_otp_email", new_callable=AsyncMock)
    def test_send_otp_success(self, mock_email, mock_create, client, mock_db):
        mock_db.user.find_unique.return_value = None

        response = client.post("/api/v1/auth/send-otp", json={"email": "new@test.com", "name": "Test"})

        assert response.status_code == 200
        assert response.json()["message"] == "OTP sent successfully"
        assert response.json()["resend_after"] == 120
        mock_create.assert_awaited_once()
        mock_email.assert_awaited_once_with("new@test.com", "Test", "123456", "signup")

    def test_send_otp_duplicate_email(self, client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT

        response = client.post("/api/v1/auth/send-otp", json={"email": "patient@test.com", "name": "Test"})

        assert response.status_code == 409
        assert "already registered" in response.json()["detail"]

    @patch("app.routers.auth.create_otp", new_callable=AsyncMock)
    def test_send_otp_registered_email_gets_conflict(self, mock_create, client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT

        response = client.post("/api/v1/auth/send-otp", json={"email": "patient@test.com", "name": "Test"})

        assert response.status_code == 409
        assert "already registered" in response.json()["detail"]
        mock_create.assert_not_awaited()

    @patch(
        "app.routers.auth.create_otp",
        new_callable=AsyncMock,
        return_value={"created": False, "resend_after": 90},
    )
    def test_send_otp_cooldown(self, mock_create, client, mock_db):
        mock_db.user.find_unique.return_value = None

        response = client.post("/api/v1/auth/send-otp", json={"email": "new@test.com", "name": "Test"})

        assert response.status_code == 429
        assert "90" in response.json()["detail"]

    @patch(
        "app.routers.auth.create_otp",
        new_callable=AsyncMock,
        return_value={
            "created": True,
            "resend_after": 120,
            "to": "new@test.com",
            "name": "Test",
            "code": "654321",
            "purpose": "password_reset",
        },
    )
    @patch("app.routers.auth.send_otp_email", new_callable=AsyncMock)
    def test_forgot_password_schedules_background_email(self, mock_email, mock_create, client, mock_db):
        mock_db.user.find_unique.return_value = SimpleNamespace(
            id="user-1", email="new@test.com", name="Test"
        )

        response = client.post("/api/v1/auth/forgot-password", json={"email": "new@test.com"})

        assert response.status_code == 200
        mock_create.assert_awaited_once()
        mock_email.assert_awaited_once_with("new@test.com", "Test", "654321", "password_reset")


class TestVerifyOtp:
    @patch("app.routers.auth.verify_otp", new_callable=AsyncMock, return_value=True)
    def test_verify_otp_success(self, mock_verify, client, mock_db):
        response = client.post("/api/v1/auth/verify-otp", json={"email": "new@test.com", "code": "123456"})

        assert response.status_code == 200
        assert response.json()["verified"] is True

    @patch("app.routers.auth.verify_otp", new_callable=AsyncMock, return_value=False)
    def test_verify_otp_invalid_code(self, mock_verify, client, mock_db):
        response = client.post("/api/v1/auth/verify-otp", json={"email": "new@test.com", "code": "000000"})

        assert response.status_code == 400
        assert "Invalid" in response.json()["detail"]


class TestSignup:
    @patch("app.routers.auth.create_access_token", return_value="mock-token")
    def test_signup_success_after_otp(self, mock_token, client, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = MOCK_PATIENT
        mock_db.emailverification.find_first.return_value = otp_row(
            email="new@test.com", purpose="signup", used=True, verifiedAt=NOW,
        )

        response = client.post("/api/v1/auth/signup", json=SIGNUP_DATA)

        assert response.status_code == 201
        body = response.json()
        assert body["access_token"] == "mock-token"
        assert body["user"]["email"] == "patient@test.com"

    @patch("app.routers.auth.create_access_token", return_value="mock-token")
    def test_patient_signup_is_auto_approved(self, mock_token, client, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = MOCK_PATIENT
        mock_db.emailverification.find_first.return_value = otp_row(
            email="new@test.com", purpose="signup", used=True, verifiedAt=NOW,
        )

        response = client.post("/api/v1/auth/signup", json=SIGNUP_DATA)

        assert response.status_code == 201
        created = mock_db.user.create.call_args.kwargs["data"]
        assert created["role"] == Role.PATIENT
        assert created["status"] == "APPROVED"

    def test_signup_no_otp_verification(self, client, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.emailverification.find_first.return_value = None

        response = client.post("/api/v1/auth/signup", json=SIGNUP_DATA)

        assert response.status_code == 400
        assert "not verified" in response.json()["detail"]

    def test_signup_duplicate_email(self, client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT

        response = client.post("/api/v1/auth/signup", json=SIGNUP_DATA)

        assert response.status_code == 409
        assert "already registered" in response.json()["detail"]


class TestTherapistSignupApproval:
    def _pending_therapist(self):
        return SimpleNamespace(
            id="therapist-new-1",
            name="New Therapist",
            email="newtherapist@test.com",
            password="x",
            role="THERAPIST",
            city="Kathmandu",
            phone="9800000003",
            specialty="Physiotherapy",
            status="PENDING",
            referralCode=None,
            tokenVersion=0,
            createdAt=NOW,
            updatedAt=NOW,
        )

    @patch("app.routers.auth.create_therapist_signup", new_callable=AsyncMock)
    @patch("app.routers.auth.send_application_received_email", new_callable=AsyncMock, return_value=True)
    @patch("app.routers.auth.create_access_token")
    def test_therapist_signup_no_token_pending_and_email_sent(
        self, mock_token, mock_email, mock_cts, client, mock_db
    ):
        pending = self._pending_therapist()
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = pending
        mock_db.emailverification.find_first.return_value = otp_row(
            email="newtherapist@test.com", purpose="signup", used=True, verifiedAt=NOW,
        )

        response = client.post(
            "/api/v1/auth/signup",
            json={
                "name": "New Therapist",
                "email": "newtherapist@test.com",
                "password": "Secret123!",
                "role": "THERAPIST",
                "specialty": "Physiotherapy",
            },
        )

        assert response.status_code == 201
        body = response.json()
        assert body["access_token"] is None
        assert body["user"]["status"] == "PENDING"
        mock_cts.assert_awaited_once()
        mock_email.assert_awaited_once_with("newtherapist@test.com", "New Therapist")
        mock_token.assert_not_called()

    @patch("app.routers.auth.create_therapist_signup", new_callable=AsyncMock)
    @patch("app.routers.auth.send_application_received_email", new_callable=AsyncMock, return_value=True)
    @patch("app.routers.auth.create_access_token")
    def test_therapist_signup_without_password_sets_must_change(
        self, mock_token, mock_email, mock_cts, client, mock_db
    ):
        pending = self._pending_therapist()
        pending.mustChangePassword = True
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = pending
        mock_db.emailverification.find_first.return_value = otp_row(
            email="newtherapist@test.com", purpose="signup", used=True, verifiedAt=NOW,
        )

        response = client.post(
            "/api/v1/auth/signup",
            json={
                "name": "New Therapist",
                "email": "newtherapist@test.com",
                "role": "THERAPIST",
                "specialty": "Physiotherapy",
            },
        )

        assert response.status_code == 201
        body = response.json()
        assert body["access_token"] is None
        assert body["user"]["status"] == "PENDING"
        assert body["user"]["mustChangePassword"] is True
        mock_token.assert_not_called()

    @patch("app.routers.auth.generate_temp_password", return_value="placeholder123")
    def test_patient_signup_requires_password(self, mock_gen, client, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.emailverification.find_first.return_value = otp_row(
            email="patient@test.com", purpose="signup", used=True, verifiedAt=NOW,
        )

        response = client.post(
            "/api/v1/auth/signup",
            json={"name": "New Patient", "email": "new@test.com", "role": "PATIENT"},
        )

        assert response.status_code == 400
        assert "Password" in response.json()["detail"]


class TestLogin:
    @patch("app.routers.auth.authenticate_user", return_value=MOCK_PATIENT)
    @patch("app.routers.auth.create_access_token", return_value="mock-token")
    def test_login_success(self, mock_token, mock_auth, client):
        response = client.post("/api/v1/auth/login", json=LOGIN_DATA)

        assert response.status_code == 200
        body = response.json()
        assert body["access_token"] == "mock-token"
        assert body["user"]["id"] == "patient-1"

    @patch("app.routers.auth.authenticate_user", return_value=None)
    def test_login_invalid_credentials(self, mock_auth, client):
        response = client.post("/api/v1/auth/login", json=LOGIN_DATA)

        assert response.status_code == 401
        assert "Invalid" in response.text


class TestLoginTherapistApprovalGate:
    def _therapist(self, status):
        return SimpleNamespace(
            id="therapist-user-1",
            name="Test Therapist",
            email="therapist@test.com",
            password="x",
            role="THERAPIST",
            status=status,
            tokenVersion=0,
        )

    @patch("app.routers.auth.authenticate_user")
    def test_login_pending_therapist_blocked(self, mock_auth, client):
        mock_auth.return_value = self._therapist("PENDING")

        response = client.post("/api/v1/auth/login", json=LOGIN_DATA)

        assert response.status_code == 403
        assert "under review" in response.json()["detail"]

    @patch("app.routers.auth.authenticate_user")
    def test_login_rejected_therapist_blocked(self, mock_auth, client):
        mock_auth.return_value = self._therapist("REJECTED")

        response = client.post("/api/v1/auth/login", json=LOGIN_DATA)

        assert response.status_code == 403
        assert "not approved" in response.json()["detail"]

    @patch("app.routers.auth.authenticate_user")
    @patch("app.routers.auth.create_access_token", return_value="mock-token")
    def test_login_approved_therapist_allowed(self, mock_token, mock_auth, client):
        mock_auth.return_value = self._therapist("APPROVED")

        response = client.post("/api/v1/auth/login", json=LOGIN_DATA)

        assert response.status_code == 200
        assert response.json()["access_token"] == "mock-token"
        assert response.json()["user"]["mustChangePassword"] is False

    @patch("app.routers.auth.create_access_token", return_value="mock-token")
    @patch("app.routers.auth.authenticate_user")
    def test_login_temp_password_user_flagged(self, mock_auth, mock_token, client):
        therapist = self._therapist("APPROVED")
        therapist.mustChangePassword = True
        mock_auth.return_value = therapist

        response = client.post("/api/v1/auth/login", json=LOGIN_DATA)

        assert response.status_code == 200
        assert response.json()["user"]["mustChangePassword"] is True


class TestMe:
    def test_get_me(self, patient_client):
        response = patient_client.get("/api/v1/auth/me")

        assert response.status_code == 200
        assert response.json()["id"] == "patient-1"
        assert response.json()["email"] == "patient@test.com"

    def test_update_me(self, patient_client, mock_db):
        mock_db.user.update.return_value = MOCK_PATIENT

        response = patient_client.put(
            "/api/v1/auth/me", json={"name": "Updated Name"}
        )

        assert response.status_code == 200
        assert response.json()["email"] == "patient@test.com"


class TestChangePassword:
    @patch("app.routers.auth.verify_password", return_value=True)
    def test_change_password_success(self, mock_verify, patient_client, mock_db):
        mock_db.user.update.return_value = MOCK_PATIENT

        response = patient_client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "secret123", "new_password": "Newpass456!"},
        )

        assert response.status_code == 204
        mock_db.user.update.assert_awaited_once()
        update_data = mock_db.user.update.await_args.kwargs["data"]
        assert update_data["mustChangePassword"] is False

    def test_change_password_wrong_current(self, patient_client):
        response = patient_client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "wrongpass", "new_password": "Newpass456!"},
        )

        assert response.status_code == 400
        assert "incorrect" in response.text

    def test_change_password_rejects_weak_new_password(self, patient_client):
        response = patient_client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "secret123", "new_password": "weak"},
        )

        assert response.status_code == 422


class TestResetPassword:
    """The reset endpoint must actually check the submitted code against a
    fresh, unused OTP — not authorize off any historic 'verified' record."""

    def _record(self, code="654321", *, expired=False):
        return otp_row(
            code,
            id="otp-reset-1",
            purpose="password_reset",
            used=True,
            verifiedAt=NOW,
            expiresAt=NOW - timedelta(minutes=1) if expired else NOW + timedelta(minutes=5),
        )

    def test_requires_matching_code(self, client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        mock_db.emailverification.find_first.return_value = self._record()

        response = client.post(
            "/api/v1/auth/reset-password",
            json={"email": "patient@test.com", "code": "000000", "new_password": "Newpass456!"},
        )

        assert response.status_code == 400
        mock_db.user.update.assert_not_awaited()
        mock_db.emailverification.delete_many.assert_not_awaited()

    def test_valid_code_resets_and_consumes_the_otp(self, client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        mock_db.emailverification.find_first.return_value = self._record(code="654321")

        response = client.post(
            "/api/v1/auth/reset-password",
            json={"email": "patient@test.com", "code": "654321", "new_password": "Newpass456!"},
        )

        assert response.status_code == 204
        consumed = mock_db.emailverification.delete_many.await_args.kwargs["where"]
        assert consumed["id"] == "otp-reset-1"
        assert consumed["verifiedAt"] == {"not": None}
        update_data = mock_db.user.update.await_args.kwargs["data"]
        assert update_data["mustChangePassword"] is False

    def test_a_token_issued_before_the_reset_is_rejected_after_it(self, client, mock_db):
        user = SimpleNamespace(id="patient-1", email="patient@test.com", role="PATIENT", tokenVersion=0)
        mock_db.user.find_unique.return_value = user
        mock_db.emailverification.find_first.return_value = self._record()

        async def apply(where, data):
            for key, change in data.items():
                bumped = isinstance(change, dict) and "increment" in change
                setattr(user, key, getattr(user, key, 0) + change["increment"] if bumped else change)
            return user

        mock_db.user.update.side_effect = apply
        token = create_access_token(user.id, user.role, user.tokenVersion)
        credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert asyncio.run(get_current_user(credentials, mock_db)) is user

        response = client.post(
            "/api/v1/auth/reset-password",
            json={"email": "patient@test.com", "code": "654321", "new_password": "Newpass456!"},
        )

        assert response.status_code == 204
        with pytest.raises(HTTPException) as rejected:
            asyncio.run(get_current_user(credentials, mock_db))
        assert rejected.value.status_code == 401
        mock_db.devicetoken.delete_many.assert_awaited_once_with(where={"userId": "patient-1"})

    def test_expired_code_is_rejected(self, client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        mock_db.emailverification.find_first.return_value = self._record(expired=True)

        response = client.post(
            "/api/v1/auth/reset-password",
            json={"email": "patient@test.com", "code": "654321", "new_password": "Newpass456!"},
        )

        assert response.status_code == 400
        mock_db.user.update.assert_not_awaited()

    def test_unknown_email_stays_generic(self, client, mock_db):
        mock_db.user.find_unique.return_value = None

        response = client.post(
            "/api/v1/auth/reset-password",
            json={"email": "nobody@test.com", "code": "654321", "new_password": "Newpass456!"},
        )

        assert response.status_code == 400
        assert "No account" not in response.text


class TestResetAttemptCap:
    """One verified reset code must not allow unlimited guesses."""

    BODY: ClassVar = {"email": "patient@test.com", "new_password": "Newpass456!"}

    def _verified_table(self, mock_db):
        table = FakeOtpTable(
            otp_row("654321", purpose="password_reset", used=True, verifiedAt=NOW)
        )
        mock_db.emailverification = table
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        return table

    def test_wrong_guesses_burn_the_code_even_for_the_right_one(self, client, mock_db):
        table = self._verified_table(mock_db)

        for _ in range(settings.otp_max_attempts):
            wrong = client.post(
                "/api/v1/auth/reset-password", json={**self.BODY, "code": "000000"}
            )
            assert wrong.status_code == 400
        right = client.post(
            "/api/v1/auth/reset-password", json={**self.BODY, "code": "654321"}
        )

        assert right.status_code == 400
        assert table.rows[0].attempts == settings.otp_max_attempts
        mock_db.user.update.assert_not_awaited()

    def test_a_right_code_within_the_limit_still_resets(self, client, mock_db):
        self._verified_table(mock_db)

        for _ in range(settings.otp_max_attempts - 1):
            client.post(
                "/api/v1/auth/reset-password", json={**self.BODY, "code": "000000"}
            )
        right = client.post(
            "/api/v1/auth/reset-password", json={**self.BODY, "code": "654321"}
        )

        assert right.status_code == 204


class TestHourlyCodeCap:
    def test_forgot_password_answers_429_once_the_hourly_cap_is_hit(
        self, client, mock_db
    ):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        spent = [
            otp_row(
                id=f"old-{i}",
                purpose="password_reset",
                used=True,
                createdAt=NOW - timedelta(minutes=10 + i),
            )
            for i in range(5)
        ]
        mock_db.emailverification = FakeOtpTable(*spent)

        response = client.post(
            "/api/v1/auth/forgot-password", json={"email": "patient@test.com"}
        )

        assert response.status_code == 429
        assert len(mock_db.emailverification.rows) == 5


class TestSupersededCodes:
    """A code that was replaced by a newer one, or never verified, must not
    authorise a signup or a password reset."""

    RESET_BODY: ClassVar = {"email": "patient@test.com", "new_password": "Newpass456!"}

    def _issue_twice(self, mock_db, email, purpose):
        table = FakeOtpTable()
        mock_db.emailverification = table

        async def issue():
            first = await create_otp(mock_db, email, purpose=purpose)
            table.rows[0].createdAt -= timedelta(minutes=10)
            table.rows[0].claimKey = claim_key(email, purpose, table.rows[0].createdAt)
            second = await create_otp(mock_db, email, purpose=purpose)
            return first["code"], second["code"]

        return asyncio.run(issue())

    def test_superseded_code_cannot_reset_a_password(self, client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        first, _ = self._issue_twice(mock_db, "patient@test.com", "password_reset")

        response = client.post(
            "/api/v1/auth/reset-password", json={**self.RESET_BODY, "code": first}
        )

        assert response.status_code == 400
        mock_db.user.update.assert_not_awaited()

    def test_unverified_current_code_cannot_reset_a_password(self, client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        _, second = self._issue_twice(mock_db, "patient@test.com", "password_reset")

        response = client.post(
            "/api/v1/auth/reset-password", json={**self.RESET_BODY, "code": second}
        )

        assert response.status_code == 400
        mock_db.user.update.assert_not_awaited()

    def test_verified_code_resets_exactly_once(self, client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        _, second = self._issue_twice(mock_db, "patient@test.com", "password_reset")
        assert asyncio.run(verify_otp(mock_db, "patient@test.com", second, "password_reset"))
        body = {**self.RESET_BODY, "code": second}

        first_try = client.post("/api/v1/auth/reset-password", json=body)
        second_try = client.post("/api/v1/auth/reset-password", json=body)

        assert first_try.status_code == 204
        assert second_try.status_code == 400
        assert mock_db.user.update.await_count == 1

    @patch("app.routers.auth.create_access_token", return_value="mock-token")
    def test_superseded_code_cannot_sign_up(self, mock_token, client, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = MOCK_PATIENT
        self._issue_twice(mock_db, "new@test.com", "signup")

        response = client.post("/api/v1/auth/signup", json=SIGNUP_DATA)

        assert response.status_code == 400
        mock_db.user.create.assert_not_awaited()

    @patch("app.routers.auth.create_access_token", return_value="mock-token")
    def test_verified_signup_code_is_consumed_by_the_signup(
        self, mock_token, client, mock_db
    ):
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = MOCK_PATIENT
        _, second = self._issue_twice(mock_db, "new@test.com", "signup")
        assert asyncio.run(verify_otp(mock_db, "new@test.com", second, "signup"))

        first_try = client.post("/api/v1/auth/signup", json=SIGNUP_DATA)
        second_try = client.post("/api/v1/auth/signup", json=SIGNUP_DATA)

        assert first_try.status_code == 201
        assert second_try.status_code == 400
        assert mock_db.user.create.await_count == 1


class TestDeleteAccount:
    @patch("app.routers.auth.verify_password", return_value=True)
    def test_delete_account_success(self, mock_verify, patient_client, mock_db):
        mock_db.user.delete.return_value = MOCK_PATIENT

        response = patient_client.post("/api/v1/auth/delete-account", json={"password": "secret123"})

        assert response.status_code == 204
        mock_db.user.delete.assert_awaited_once_with(where={"id": MOCK_PATIENT.id})

    def test_delete_account_without_password(self, patient_client, mock_db):
        mock_db.user.delete.return_value = MOCK_PATIENT

        response = patient_client.post("/api/v1/auth/delete-account", json={})

        assert response.status_code == 204
        mock_db.user.delete.assert_awaited_once_with(where={"id": MOCK_PATIENT.id})

    @patch("app.routers.auth.verify_password", return_value=False)
    def test_delete_account_wrong_password(self, mock_verify, patient_client):
        response = patient_client.post(
            "/api/v1/auth/delete-account", json={"password": "wrongpass"}
        )

        assert response.status_code == 400
        assert "incorrect" in response.text

    def test_delete_account_requires_auth(self, client):
        response = client.post("/api/v1/auth/delete-account", json={"password": "x"})
        assert response.status_code in (401, 403)


class TestLogout:
    def test_logout(self, client):
        response = client.post("/api/v1/auth/logout")
        assert response.status_code == 204


class TestAuthGuard:
    def test_get_me_requires_auth(self, client):
        response = client.get("/api/v1/auth/me")
        assert response.status_code == 401
