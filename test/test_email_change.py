"""SCRUM-90: the two-step, verified email change (POST /auth/email-change/*)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from prisma.errors import UniqueViolationError

from app import get_current_user, get_current_user_lenient
from app.config import settings

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_USER, _test_app
from .otp_fakes import otp_row

REQUEST = "/api/v1/auth/email-change/request"
CONFIRM = "/api/v1/auth/email-change/confirm"
NEW = "new.address@test.com"

OTHER_USER = SimpleNamespace(id="someone-else", email=NEW, role="PATIENT")


def _as(user):
    _test_app.dependency_overrides[get_current_user] = lambda: user
    _test_app.dependency_overrides[get_current_user_lenient] = lambda: user


def _created(code="123456", to=NEW):
    return {
        "created": True,
        "resend_after": 120,
        "to": to,
        "name": "Test Patient",
        "code": code,
        "purpose": "email_change",
    }


def _row(code="123456", **over):
    return otp_row(code, email=NEW, purpose="email_change", **over)


class TestRequestCode:
    @patch("app.routers.auth.send_otp_email", new_callable=AsyncMock)
    @patch("app.routers.auth.create_otp", new_callable=AsyncMock)
    def test_sends_a_code_to_the_new_address(
        self, mock_create, mock_email, patient_client, mock_db
    ):
        mock_create.return_value = _created()

        response = patient_client.post(REQUEST, json={"newEmail": NEW})

        assert response.status_code == 200
        assert response.json() == {"message": "OTP sent successfully", "resend_after": 120}
        kwargs = mock_create.await_args.kwargs
        assert kwargs["email"] == NEW
        assert kwargs["purpose"] == "email_change"
        mock_email.assert_awaited_once_with(NEW, "Test Patient", "123456", "email_change")
        mock_db.user.update.assert_not_awaited()

    @patch("app.routers.auth.send_otp_email", new_callable=AsyncMock)
    @patch("app.routers.auth.create_otp", new_callable=AsyncMock)
    def test_address_is_trimmed_and_lowercased(
        self, mock_create, mock_email, patient_client
    ):
        mock_create.return_value = _created()

        response = patient_client.post(REQUEST, json={"newEmail": "  New.Address@Test.COM "})

        assert response.status_code == 200
        assert mock_create.await_args.kwargs["email"] == NEW

    @patch("app.routers.auth.create_otp", new_callable=AsyncMock)
    def test_therapist_may_change_too(self, mock_create, therapist_client):
        mock_create.return_value = _created()
        with patch("app.routers.auth.send_otp_email", new_callable=AsyncMock):
            response = therapist_client.post(REQUEST, json={"newEmail": NEW})

        assert response.status_code == 200

    @patch("app.routers.auth.create_otp", new_callable=AsyncMock)
    def test_taken_address_is_409(self, mock_create, patient_client, mock_db):
        mock_db.user.find_first.return_value = OTHER_USER

        response = patient_client.post(REQUEST, json={"newEmail": NEW})

        assert response.status_code == 409
        assert response.json()["detail"] == "That email is already in use."
        mock_create.assert_not_awaited()
        # case-insensitive, and never the caller's own row
        where = mock_db.user.find_first.await_args.kwargs["where"]
        assert where["email"] == {"equals": NEW, "mode": "insensitive"}
        assert where["id"] == {"not": MOCK_PATIENT.id}

    @patch("app.routers.auth.create_otp", new_callable=AsyncMock)
    def test_same_address_is_400(self, mock_create, patient_client):
        response = patient_client.post(REQUEST, json={"newEmail": "Patient@Test.com"})

        assert response.status_code == 400
        assert "already your email" in response.json()["detail"]
        mock_create.assert_not_awaited()

    @patch("app.routers.auth.create_otp", new_callable=AsyncMock)
    def test_google_linked_account_is_400(self, mock_create, client):
        _as(SimpleNamespace(**{**vars(MOCK_PATIENT), "googleId": "g-123"}))

        response = client.post(REQUEST, json={"newEmail": NEW})

        assert response.status_code == 400
        assert "Google" in response.json()["detail"]
        mock_create.assert_not_awaited()

    @patch("app.routers.auth.create_otp", new_callable=AsyncMock)
    def test_admin_is_refused(self, mock_create, admin_client):
        response = admin_client.post(REQUEST, json={"newEmail": NEW})

        assert response.status_code == 403
        mock_create.assert_not_awaited()

    @patch("app.routers.auth.create_otp", new_callable=AsyncMock)
    def test_cooldown_is_429(self, mock_create, patient_client):
        mock_create.return_value = {"created": False, "resend_after": 77}

        response = patient_client.post(REQUEST, json={"newEmail": NEW})

        assert response.status_code == 429
        assert "77" in response.json()["detail"]

    def test_malformed_address_is_422(self, patient_client):
        response = patient_client.post(REQUEST, json={"newEmail": "not-an-email"})

        assert response.status_code == 422

    def test_unauthenticated_is_401(self, client):
        response = client.post(REQUEST, json={"newEmail": NEW})

        assert response.status_code == 401

    def test_code_is_stored_hashed_against_the_new_address(self, patient_client, mock_db):
        """The real OTP service, not a stub: a distinct purpose, salted hash."""
        mock_db.emailverification.find_first.return_value = None
        mock_db.emailverification.create.return_value = SimpleNamespace(id="otp-9")

        with patch("app.routers.auth.send_otp_email", new_callable=AsyncMock) as sent:
            response = patient_client.post(REQUEST, json={"newEmail": NEW})

        assert response.status_code == 200
        stored = mock_db.emailverification.create.await_args.kwargs["data"]
        assert stored["email"] == NEW
        assert stored["purpose"] == "email_change"
        assert stored["salt"] and stored["code"] != sent.await_args.args[2]


class TestConfirm:
    def _updated(self, **over):
        fields = {**vars(MOCK_PATIENT), "email": NEW, **over}
        return SimpleNamespace(**fields)

    @patch("app.routers.auth.send_email_changed_notice", new_callable=AsyncMock)
    def test_correct_code_changes_the_email_and_returns_the_user(
        self, mock_notice, patient_client, mock_db
    ):
        mock_db.emailverification.find_first.return_value = _row()
        mock_db.user.update.return_value = self._updated()

        response = patient_client.post(CONFIRM, json={"newEmail": NEW, "code": "123456"})

        assert response.status_code == 200
        body = response.json()
        assert body["email"] == NEW
        assert body["id"] == MOCK_PATIENT.id
        assert body["role"] == "PATIENT"
        data = mock_db.user.update.await_args.kwargs["data"]
        assert data == {"email": NEW}  # no tokenVersion bump: sessions stay valid
        mock_notice.assert_awaited_once_with("patient@test.com", "Test Patient", NEW)

    def test_therapist_confirm(self, therapist_client, mock_db):
        mock_db.emailverification.find_first.return_value = _row()
        mock_db.user.update.return_value = SimpleNamespace(
            **{**vars(MOCK_THERAPIST_USER), "email": NEW}
        )
        mock_db.therapist.find_unique.return_value = None

        with patch("app.routers.auth.send_email_changed_notice", new_callable=AsyncMock):
            response = therapist_client.post(
                CONFIRM, json={"newEmail": NEW, "code": "123456"}
            )

        assert response.status_code == 200
        assert response.json()["email"] == NEW
        assert response.json()["role"] == "THERAPIST"

    def test_wrong_code_is_400_and_the_attempt_is_counted(self, patient_client, mock_db):
        mock_db.emailverification.find_first.return_value = _row("123456")

        response = patient_client.post(CONFIRM, json={"newEmail": NEW, "code": "000000"})

        assert response.status_code == 400
        assert response.json()["detail"] == "Invalid or expired verification code"
        mock_db.user.update.assert_not_awaited()
        counted = mock_db.emailverification.update_many.await_args.kwargs
        assert counted["data"] == {"attempts": {"increment": 1}}

    def test_expired_code_is_400(self, patient_client, mock_db):
        mock_db.emailverification.find_first.return_value = _row(
            expiresAt=datetime.now(timezone.utc) - timedelta(minutes=1)
        )

        response = patient_client.post(CONFIRM, json={"newEmail": NEW, "code": "123456"})

        assert response.status_code == 400
        mock_db.user.update.assert_not_awaited()

    def test_exhausted_attempts_reject_even_the_right_code(self, patient_client, mock_db):
        mock_db.emailverification.find_first.return_value = _row(
            attempts=settings.otp_max_attempts
        )

        response = patient_client.post(CONFIRM, json={"newEmail": NEW, "code": "123456"})

        assert response.status_code == 400
        mock_db.user.update.assert_not_awaited()

    def test_no_pending_code_is_400(self, patient_client, mock_db):
        mock_db.emailverification.find_first.return_value = None

        response = patient_client.post(CONFIRM, json={"newEmail": NEW, "code": "123456"})

        assert response.status_code == 400

    def test_a_code_for_address_a_cannot_confirm_address_b(self, patient_client, mock_db):
        """Codes are looked up by the address in the request: the one mailed to
        NEW is not found when the caller names another address."""
        issued_for = NEW

        async def find_first(**kw):
            where = kw["where"]
            if where["email"] == issued_for and where["purpose"] == "email_change":
                return _row()
            return None

        mock_db.emailverification.find_first.side_effect = find_first

        response = patient_client.post(
            CONFIRM, json={"newEmail": "other.address@test.com", "code": "123456"}
        )

        assert response.status_code == 400
        mock_db.user.update.assert_not_awaited()

    def test_a_code_of_another_purpose_is_not_accepted(self, patient_client, mock_db):
        async def find_first(**kw):
            if kw["where"]["purpose"] == "email_change":
                return None
            return otp_row("123456", email=NEW, purpose="login")

        mock_db.emailverification.find_first.side_effect = find_first

        response = patient_client.post(CONFIRM, json={"newEmail": NEW, "code": "123456"})

        assert response.status_code == 400

    def test_address_taken_meanwhile_is_409_and_keeps_the_code(
        self, patient_client, mock_db
    ):
        mock_db.user.find_first.return_value = OTHER_USER
        mock_db.emailverification.find_first.return_value = _row()

        response = patient_client.post(CONFIRM, json={"newEmail": NEW, "code": "123456"})

        assert response.status_code == 409
        assert response.json()["detail"] == "That email is already in use."
        mock_db.emailverification.update_many.assert_not_awaited()

    def test_uniqueness_race_at_write_time_is_409(self, patient_client, mock_db):
        mock_db.emailverification.find_first.return_value = _row()
        mock_db.user.update.side_effect = _unique_violation()

        response = patient_client.post(CONFIRM, json={"newEmail": NEW, "code": "123456"})

        assert response.status_code == 409
        assert response.json()["detail"] == "That email is already in use."

    def test_google_linked_account_is_400(self, client, mock_db):
        _as(SimpleNamespace(**{**vars(MOCK_PATIENT), "googleId": "g-123"}))

        response = client.post(CONFIRM, json={"newEmail": NEW, "code": "123456"})

        assert response.status_code == 400
        mock_db.user.update.assert_not_awaited()

    def test_same_address_is_400(self, patient_client, mock_db):
        response = patient_client.post(
            CONFIRM, json={"newEmail": "patient@test.com", "code": "123456"}
        )

        assert response.status_code == 400
        mock_db.user.update.assert_not_awaited()

    def test_admin_is_refused(self, admin_client, mock_db):
        response = admin_client.post(CONFIRM, json={"newEmail": NEW, "code": "123456"})

        assert response.status_code == 403
        mock_db.user.update.assert_not_awaited()

    def test_unauthenticated_is_401(self, client):
        response = client.post(CONFIRM, json={"newEmail": NEW, "code": "123456"})

        assert response.status_code == 401

    def test_the_code_can_be_used_only_once(self, patient_client, mock_db):
        mock_db.emailverification.find_first.return_value = _row()
        mock_db.emailverification.update_many.return_value = 0  # someone else spent it

        response = patient_client.post(CONFIRM, json={"newEmail": NEW, "code": "123456"})

        assert response.status_code == 400
        mock_db.user.update.assert_not_awaited()


def _unique_violation():
    error = UniqueViolationError.__new__(UniqueViolationError)
    Exception.__init__(error, "Unique constraint failed on the fields: (`email`)")
    return error


class TestEmailTemplates:
    def test_otp_mail_for_this_purpose_says_what_it_is_for(self):
        from app.services.otp import _render_otp_email

        html = _render_otp_email("Test Patient", "654321", "email_change")

        assert "654321" in html
        assert "Confirm your new email" in html

    def test_notice_to_the_old_address_names_the_new_one(self):
        from app.services.email.notifications import _render_email_changed_email

        html = _render_email_changed_email("Test Patient", NEW)

        assert NEW in html
        assert "changed" in html
