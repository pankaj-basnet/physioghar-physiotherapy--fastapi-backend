from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from google.auth import exceptions as google_exceptions
from prisma.errors import UniqueViolationError

from app.services import google_auth
from app.services.google_auth import (
    GoogleAccountConflictError,
    GoogleAuthConfigError,
    GoogleAuthUnavailableError,
    find_or_create_google_user,
    verify_google_credential,
)

from app import get_current_user, get_current_user_lenient

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_USER, NOW, _test_app

GOOGLE_USER = {
    "email": "new@gmail.com",
    "name": "New Googler",
    "picture": None,
    "google_id": "google-sub-1",
}

ID_TOKEN_CLAIMS = {
    "iss": "https://accounts.google.com",
    "sub": "google-sub-1",
    "email": "New@Gmail.com",
    "email_verified": True,
    "name": "New Googler",
}


def _user(**overrides):
    base = vars(MOCK_PATIENT) | {"googleId": None, "mustChangePassword": False}
    return SimpleNamespace(**(base | overrides))


def _created_user(data):
    defaults = {
        "id": "new-user-1",
        "city": None,
        "phone": None,
        "specialty": None,
        "tokenVersion": 0,
        "mustChangePassword": False,
        "referredById": None,
        "createdAt": NOW,
        "updatedAt": NOW,
    }
    return SimpleNamespace(**(defaults | data))


@pytest.fixture
def google_configured(monkeypatch):
    monkeypatch.setattr(google_auth.settings, "google_client_id", "web-id, android-id")


class TestVerifyGoogleCredential:
    async def test_missing_client_id_raises_config_error(self, monkeypatch):
        monkeypatch.setattr(google_auth.settings, "google_client_id", "")
        with pytest.raises(GoogleAuthConfigError):
            await verify_google_credential("token")

    @patch("app.services.google_auth.id_token.verify_oauth2_token")
    async def test_valid_token_returns_normalized_identity(self, mock_verify, google_configured):
        mock_verify.return_value = ID_TOKEN_CLAIMS

        result = await verify_google_credential("token")

        assert result == {
            "email": "new@gmail.com",
            "name": "New Googler",
            "picture": None,
            "google_id": "google-sub-1",
        }
        # Every configured client ID is an accepted audience.
        assert mock_verify.call_args.args[2] == ["web-id", "android-id"]

    @patch("app.services.google_auth.id_token.verify_oauth2_token")
    async def test_unverified_email_is_rejected(self, mock_verify, google_configured):
        mock_verify.return_value = ID_TOKEN_CLAIMS | {"email_verified": False}
        assert await verify_google_credential("token") is None

    @patch("app.services.google_auth.id_token.verify_oauth2_token")
    async def test_string_true_email_verified_is_accepted(self, mock_verify, google_configured):
        mock_verify.return_value = ID_TOKEN_CLAIMS | {"email_verified": "true"}
        assert (await verify_google_credential("token"))["email"] == "new@gmail.com"

    @patch("app.services.google_auth.id_token.verify_oauth2_token")
    async def test_invalid_token_returns_none(self, mock_verify, google_configured):
        mock_verify.side_effect = ValueError("Token has wrong audience")
        assert await verify_google_credential("token") is None

    @patch("app.services.google_auth.id_token.verify_oauth2_token")
    async def test_cert_fetch_failure_is_unavailable(self, mock_verify, google_configured):
        mock_verify.side_effect = google_exceptions.TransportError("timeout")
        with pytest.raises(GoogleAuthUnavailableError):
            await verify_google_credential("token")


class TestFindOrCreateGoogleUser:
    async def test_existing_linked_user_is_found_by_google_id(self, mock_db):
        linked = _user(googleId="google-sub-1")
        mock_db.user.find_unique.return_value = linked

        user, created = await find_or_create_google_user(mock_db, GOOGLE_USER)

        assert (user, created) == (linked, False)
        mock_db.user.create.assert_not_awaited()
        mock_db.user.update.assert_not_awaited()

    async def test_existing_email_user_gets_google_id_linked(self, mock_db):
        existing = _user(email="new@gmail.com")
        linked = _user(email="new@gmail.com", googleId="google-sub-1")
        mock_db.user.find_unique.side_effect = [None, existing]
        mock_db.user.update.return_value = linked

        user, created = await find_or_create_google_user(mock_db, GOOGLE_USER)

        assert (user, created) == (linked, False)
        mock_db.user.update.assert_awaited_once_with(
            where={"id": existing.id}, data={"googleId": "google-sub-1"}
        )

    async def test_email_linked_to_other_google_account_conflicts(self, mock_db):
        mock_db.user.find_unique.side_effect = [None, _user(googleId="someone-else")]

        with pytest.raises(GoogleAccountConflictError):
            await find_or_create_google_user(mock_db, GOOGLE_USER)
        mock_db.user.update.assert_not_awaited()

    async def test_new_user_is_created_as_approved_patient(self, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.side_effect = lambda data: _created_user(data)

        user, created = await find_or_create_google_user(mock_db, GOOGLE_USER, role="PATIENT")

        assert created is True
        data = mock_db.user.create.await_args.kwargs["data"]
        assert data["role"] == "PATIENT"
        assert data["status"] == "APPROVED"
        assert data["googleId"] == "google-sub-1"
        assert data["referralCode"]
        assert data["password"].startswith("$2")  # stored hashed
        # The random password is unknown to the user, so they may set one.
        assert data["hasPassword"] is False

    async def test_new_therapist_via_google_is_refused(self, mock_db):
        mock_db.user.find_unique.return_value = None

        with pytest.raises(ValueError, match="therapist application"):
            await find_or_create_google_user(mock_db, GOOGLE_USER, role="THERAPIST")
        mock_db.user.create.assert_not_awaited()

    async def test_valid_referral_code_is_attributed(self, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.find_first.return_value = MOCK_PATIENT
        mock_db.user.create.side_effect = lambda data: _created_user(data)

        await find_or_create_google_user(mock_db, GOOGLE_USER, referral_code=" SAHA-TEST1234 ")

        data = mock_db.user.create.await_args.kwargs["data"]
        assert data["referredByCode"] == "SAHA-TEST1234"
        assert data["referredById"] == MOCK_PATIENT.id

    async def test_a_therapist_can_refer_a_patient(self, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.find_first.return_value = MOCK_THERAPIST_USER
        mock_db.user.create.side_effect = lambda data: _created_user(data)

        await find_or_create_google_user(mock_db, GOOGLE_USER, referral_code="ther-code")

        data = mock_db.user.create.await_args.kwargs["data"]
        assert data["referredById"] == MOCK_THERAPIST_USER.id
        assert data["referredByCode"] == "THER-CODE"

    async def test_own_email_code_is_ignored(self, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.find_first.return_value = _user(id="other", email=GOOGLE_USER["email"])
        mock_db.user.create.side_effect = lambda data: _created_user(data)

        await find_or_create_google_user(mock_db, GOOGLE_USER, referral_code="SAHA-X")

        assert "referredById" not in mock_db.user.create.await_args.kwargs["data"]

    async def test_concurrent_create_falls_back_to_linking(self, mock_db):
        raced = _user(email="new@gmail.com")
        linked = _user(email="new@gmail.com", googleId="google-sub-1")
        mock_db.user.find_unique.side_effect = [None, None, raced]
        mock_db.user.create.side_effect = UniqueViolationError(
            {"user_facing_error": {"message": "Unique constraint failed"}}
        )
        mock_db.user.update.return_value = linked

        user, created = await find_or_create_google_user(mock_db, GOOGLE_USER)

        assert (user, created) == (linked, False)


class TestGoogleAuthEndpoint:
    URL = "/api/v1/auth/google"

    @patch("app.routers.auth.verify_google_credential", new_callable=AsyncMock)
    def test_new_patient_signs_up_and_gets_token(self, mock_verify, client, mock_db):
        mock_verify.return_value = GOOGLE_USER
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.side_effect = lambda data: _created_user(data)

        response = client.post(self.URL, json={"credential": "id-token"})

        assert response.status_code == 200
        body = response.json()
        assert body["access_token"]
        assert body["user"]["email"] == "new@gmail.com"
        assert body["user"]["role"] == "PATIENT"

    @patch("app.routers.auth.notify_referral_joined", new_callable=AsyncMock)
    @patch("app.routers.auth.verify_google_credential", new_callable=AsyncMock)
    def test_referred_signup_notifies_referrer(self, mock_verify, mock_notify, client, mock_db):
        mock_verify.return_value = GOOGLE_USER
        mock_db.user.find_unique.return_value = None
        mock_db.user.find_first.return_value = MOCK_PATIENT
        mock_db.user.create.side_effect = lambda data: _created_user(data)

        response = client.post(
            self.URL, json={"credential": "id-token", "referralCode": "SAHA-TEST1234"}
        )

        assert response.status_code == 200
        mock_notify.assert_awaited_once()
        assert mock_notify.await_args.kwargs["referrer_user_id"] == MOCK_PATIENT.id

    @patch("app.routers.auth.verify_google_credential", new_callable=AsyncMock)
    def test_existing_user_logs_in(self, mock_verify, client, mock_db):
        mock_verify.return_value = GOOGLE_USER | {"email": MOCK_PATIENT.email}
        mock_db.user.find_unique.return_value = _user(googleId="google-sub-1")

        response = client.post(self.URL, json={"credential": "id-token"})

        assert response.status_code == 200
        assert response.json()["user"]["id"] == MOCK_PATIENT.id
        mock_db.user.create.assert_not_awaited()

    @patch("app.routers.auth.verify_google_credential", new_callable=AsyncMock)
    def test_invalid_credential_is_401(self, mock_verify, client):
        mock_verify.return_value = None

        response = client.post(self.URL, json={"credential": "bad"})

        assert response.status_code == 401

    @patch("app.routers.auth.verify_google_credential", new_callable=AsyncMock)
    def test_unconfigured_google_is_503(self, mock_verify, client):
        mock_verify.side_effect = GoogleAuthConfigError("Google Sign-In is not configured")

        response = client.post(self.URL, json={"credential": "id-token"})

        assert response.status_code == 503

    @patch("app.routers.auth.verify_google_credential", new_callable=AsyncMock)
    def test_conflicting_google_account_is_409(self, mock_verify, client, mock_db):
        mock_verify.return_value = GOOGLE_USER
        mock_db.user.find_unique.side_effect = [None, _user(googleId="someone-else")]

        response = client.post(self.URL, json={"credential": "id-token"})

        assert response.status_code == 409

    @patch("app.routers.auth.verify_google_credential", new_callable=AsyncMock)
    def test_new_therapist_is_400(self, mock_verify, client, mock_db):
        mock_verify.return_value = GOOGLE_USER
        mock_db.user.find_unique.return_value = None

        response = client.post(self.URL, json={"credential": "id-token", "role": "THERAPIST"})

        assert response.status_code == 400
        assert "therapist application" in response.json()["detail"]

    @patch("app.routers.auth.verify_google_credential", new_callable=AsyncMock)
    def test_pending_therapist_signs_in(self, mock_verify, client, mock_db):
        # SCRUM-136: pending therapists log in; the API restricts the routes.
        mock_verify.return_value = GOOGLE_USER
        pending = SimpleNamespace(**vars(MOCK_THERAPIST_USER) | {"status": "PENDING", "googleId": "google-sub-1"})
        mock_db.user.find_unique.return_value = pending

        response = client.post(self.URL, json={"credential": "id-token"})

        assert response.status_code == 200
        body = response.json()
        assert body["access_token"]
        assert body["user"]["status"] == "PENDING"

    @patch("app.routers.auth.verify_google_credential", new_callable=AsyncMock)
    def test_rejected_therapist_is_403(self, mock_verify, client, mock_db):
        mock_verify.return_value = GOOGLE_USER
        rejected = SimpleNamespace(**vars(MOCK_THERAPIST_USER) | {"status": "REJECTED", "googleId": "google-sub-1"})
        mock_db.user.find_unique.return_value = rejected

        response = client.post(self.URL, json={"credential": "id-token"})

        assert response.status_code == 403
        assert response.json()["detail"] == (
            "Your application was not approved. Please contact support."
        )

    def test_empty_credential_is_422(self, client):
        assert client.post(self.URL, json={"credential": ""}).status_code == 422


class TestSetPasswordWithoutCurrent:
    """Google-created accounts (hasPassword=False) set a first password from
    settings without a current one; everyone else must still supply it."""

    URL = "/api/v1/auth/change-password"

    @pytest.fixture
    def google_user_client(self, client):
        user = _user(googleId="google-sub-1", hasPassword=False)
        # /auth/me resolves the user through the lenient variant.
        for dep in (get_current_user, get_current_user_lenient):
            _test_app.dependency_overrides[dep] = lambda: user
        yield client
        for dep in (get_current_user, get_current_user_lenient):
            _test_app.dependency_overrides.pop(dep, None)

    def test_google_user_sets_password_without_current(self, google_user_client, mock_db):
        response = google_user_client.post(self.URL, json={"new_password": "Newpass456!"})

        assert response.status_code == 204
        data = mock_db.user.update.await_args.kwargs["data"]
        assert data["hasPassword"] is True
        assert data["password"].startswith("$2")
        assert data["password"] != "Newpass456!"

    def test_google_user_ignores_bogus_current_password(self, google_user_client, mock_db):
        response = google_user_client.post(
            self.URL, json={"current_password": "whatever", "new_password": "Newpass456!"}
        )

        assert response.status_code == 204

    def test_google_user_still_gets_strength_check(self, google_user_client, mock_db):
        response = google_user_client.post(self.URL, json={"new_password": "weak"})

        assert response.status_code == 422
        mock_db.user.update.assert_not_awaited()

    def test_password_user_must_give_current(self, patient_client, mock_db):
        response = patient_client.post(self.URL, json={"new_password": "Newpass456!"})

        assert response.status_code == 400
        assert "incorrect" in response.text
        mock_db.user.update.assert_not_awaited()

    @patch("app.routers.auth.verify_password", side_effect=[True, False])
    def test_password_change_keeps_has_password_true(self, mock_verify, patient_client, mock_db):
        response = patient_client.post(
            self.URL, json={"current_password": "Oldpass123!", "new_password": "Newpass456!"}
        )

        assert response.status_code == 204
        assert mock_db.user.update.await_args.kwargs["data"]["hasPassword"] is True

    def test_me_reports_has_password_false(self, google_user_client):
        response = google_user_client.get("/api/v1/auth/me")

        assert response.status_code == 200
        assert response.json()["hasPassword"] is False
