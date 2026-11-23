"""The /auth/phone/* endpoints, against in-memory tables and a fake SMS provider.

The app here registers the production error handlers, so error bodies are the
real envelope.
"""

from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import get_current_user, get_current_user_lenient, get_db
from app.config import settings
from app.exceptions import register_exception_handlers
from app.routers import auth_router
from app.routers.phone_auth import router as phone_auth_router
from app.tokens import decode_access_token
from app.services import phone_otp
from app.services.auth import create_access_token, hash_password, verify_password
from app.services.sms import send
from app.services.sms.base import SendResult

from .phone_otp_fakes import PHONE, phone_otp_db, phone_otp_row, phone_user
from .sms_fakes import FakeSmsProvider

BASE = "/api/v1/auth/phone"
INVALID_CODE = "Invalid or expired verification code"
NEUTRAL_LOGIN = {"resendAfter": settings.otp_resend_cooldown_seconds}
STRONG = "NewPass#123"
REUSE_MESSAGE = "You cannot reuse a previously used password. Please choose a new password."


class Harness:
    def __init__(self, *users):
        self.db = phone_otp_db(users=users)
        self.provider = FakeSmsProvider()
        self.email = AsyncMock()
        self.app = FastAPI()
        register_exception_handlers(self.app)
        self.app.include_router(phone_auth_router, prefix="/api/v1")
        self.app.include_router(auth_router, prefix="/api/v1")
        self.app.dependency_overrides[get_db] = lambda: self.db
        self.client = TestClient(self.app, raise_server_exceptions=True)

    def act_as(self, user):
        self.app.dependency_overrides[get_current_user] = lambda: user
        self.app.dependency_overrides[get_current_user_lenient] = lambda: user

    def post(self, path, json=None, headers=None):
        return self.client.post(f"{BASE}{path}", json=json, headers=headers)

    @property
    def last_sms_code(self) -> str:
        return self.provider.sent[-1][1].split()[0]

    @property
    def last_email_code(self) -> str:
        return self.email.await_args.args[2]


@pytest.fixture
def make():
    """Builds the app around the given users, with SMS and email faked."""
    send.reset_state()
    with ExitStack() as stack:

        def build(*users) -> Harness:
            h = Harness(*users)
            stack.enter_context(patch.object(send, "get_provider", return_value=h.provider))
            stack.enter_context(patch.object(phone_otp, "send_otp_email", new=h.email))
            return h

        yield build
    send.reset_state()


def patient(**over):
    return phone_user(**over)


# --- signed-in phone verification -------------------------------------------


class TestSendVerificationCode:
    def test_sends_an_sms_to_the_callers_own_phone(self, make):
        user = patient(phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)

        response = h.post("/send-otp")

        assert response.status_code == 202
        assert response.json() == {
            "resendAfter": settings.otp_resend_cooldown_seconds,
            "expiresIn": settings.otp_expire_minutes * 60,
        }
        assert [to for to, _ in h.provider.sent] == ["9812345678"]
        (row,) = h.db.phoneotp.rows
        assert (row.phoneE164, row.purpose, row.userId) == (PHONE, "phone_verify", user.id)
        h.email.assert_not_awaited()

    def test_requires_a_signed_in_user(self, make):
        h = make()

        assert h.post("/send-otp").status_code in (401, 403)

    def test_no_phone_on_the_account(self, make):
        user = patient(phone=None, phoneE164=None, phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)

        response = h.post("/send-otp")

        assert response.status_code == 400
        assert response.json()["message"] == "No phone number on this account"
        assert h.provider.sent == []

    def test_already_verified(self, make):
        user = patient()
        h = make(user)
        h.act_as(user)

        response = h.post("/send-otp")

        assert response.status_code == 400
        assert response.json()["message"] == "Phone number is already verified"

    def test_a_number_verified_on_another_account_is_a_conflict(self, make):
        user = patient(phoneVerifiedAt=None)
        owner = patient(id="patient-2", email="other@test.com")
        h = make(user, owner)
        h.act_as(user)

        response = h.post("/send-otp")

        assert response.status_code == 409
        assert response.json()["message"] == "This phone number is already verified on another account"
        assert h.provider.sent == []

    def test_a_second_request_inside_the_cooldown_is_a_429_with_resend_after(self, make):
        user = patient(phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)
        h.post("/send-otp")

        response = h.post("/send-otp")

        body = response.json()
        assert response.status_code == 429
        assert 0 < body["resendAfter"] <= settings.otp_resend_cooldown_seconds
        assert response.headers["Retry-After"] == str(body["resendAfter"])
        assert len(h.provider.sent) == 1

    def test_the_hourly_per_user_cap_is_a_429_with_resend_after(self, make):
        user = patient(phoneVerifiedAt=None)
        used = [
            phone_otp_row(
                id=f"o{i}", phoneE164=f"+977981111111{i}", purpose="phone_verify",
                createdAt=datetime.now(UTC) - timedelta(minutes=10 + i),
                usedAt=datetime.now(UTC) - timedelta(minutes=5),
            )
            for i in range(3)
        ]
        h = make(user)
        h.db.phoneotp.rows.extend(used)
        h.act_as(user)

        response = h.post("/send-otp")

        assert response.status_code == 429
        assert response.json()["resendAfter"] > 0
        assert h.provider.sent == []

    def test_the_hourly_per_address_cap_is_a_429_with_resend_after(self, make):
        user = patient(phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)
        ip_hash = phone_otp.hash_ip("testclient")
        for i in range(phone_otp.MAX_SMS_PER_IP_PER_HOUR):
            h.db.smsmessage.add(ipHash=ip_hash, createdAt=datetime.now(UTC) - timedelta(minutes=5 + i))

        response = h.post("/send-otp")

        assert response.status_code == 429
        assert response.json()["resendAfter"] > 0
        assert h.provider.sent == []

    def test_the_address_is_the_one_the_rate_limiter_sees(self, make):
        user = patient(phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)
        for i in range(phone_otp.MAX_SMS_PER_IP_PER_HOUR):
            h.db.smsmessage.add(
                ipHash=phone_otp.hash_ip("203.0.113.7"),
                createdAt=datetime.now(UTC) - timedelta(minutes=5 + i),
            )

        forwarded = h.post("/send-otp", headers={"X-Forwarded-For": "203.0.113.7, 10.0.0.1"})
        other = h.post("/send-otp", headers={"X-Forwarded-For": "203.0.113.8"})

        assert forwarded.status_code == 429
        assert other.status_code == 202

    def test_sms_unavailable_is_a_503_and_never_an_email(self, make):
        user = patient(phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)
        h.provider.enabled = False

        response = h.post("/send-otp")

        assert response.status_code == 503
        assert response.json()["message"] == "SMS is unavailable right now. Try again later."
        h.email.assert_not_awaited()

    def test_a_failed_send_does_not_hold_the_cooldown(self, make):
        user = patient(phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)
        h.provider.results = [SendResult(ok=False, code="network")]

        assert h.post("/send-otp").status_code == 503
        (row,) = h.db.phoneotp.rows
        assert row.usedAt is not None
        assert h.post("/send-otp").status_code == 202

    def test_failed_sends_still_count_toward_the_users_hourly_cap(self, make):
        user = patient(phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)
        h.provider.enabled = False

        for _ in range(phone_otp.MAX_VERIFY_CODES_PER_USER_PER_HOUR):
            assert h.post("/send-otp").status_code == 503
        response = h.post("/send-otp")

        assert response.status_code == 429
        assert response.json()["resendAfter"] > 0

    def test_five_failed_sends_exhaust_the_per_phone_cap(self, make):
        first = patient(phoneVerifiedAt=None)
        second = patient(id="patient-2", email="other@test.com", phoneVerifiedAt=None)
        h = make(first, second)
        h.provider.enabled = False

        for user, attempts in ((first, 3), (second, 2)):
            h.act_as(user)
            for _ in range(attempts):
                assert h.post("/send-otp").status_code == 503
        assert phone_otp.MAX_CODES_PER_PHONE_PER_HOUR == 5
        response = h.post("/send-otp")

        assert response.status_code == 429
        assert len(h.db.phoneotp.rows) == 5

    def test_a_cap_reached_is_a_503_too(self, make):
        user = patient(phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)
        h.db.smsmessage.add(costNpr=settings.sms_monthly_cap_npr)

        assert h.post("/send-otp").status_code == 503


class TestVerifyCode:
    def _sent(self, make):
        user = patient(phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)
        h.post("/send-otp")
        return h, user

    def test_the_right_code_verifies_the_phone(self, make):
        h, user = self._sent(make)

        response = h.post("/verify-otp", {"code": h.last_sms_code})

        assert response.status_code == 200
        assert response.json() == {"phoneVerified": True}
        assert user.phoneVerifiedAt is not None

    def test_a_wrong_code_is_refused(self, make):
        h, user = self._sent(make)

        response = h.post("/verify-otp", {"code": "000000" if h.last_sms_code != "000000" else "111111"})

        assert response.status_code == 400
        assert response.json()["message"] == INVALID_CODE
        assert user.phoneVerifiedAt is None

    def test_a_code_works_once(self, make):
        h, user = self._sent(make)
        code = h.last_sms_code
        h.post("/verify-otp", {"code": code})
        user.phoneVerifiedAt = None

        assert h.post("/verify-otp", {"code": code}).status_code == 400
        assert user.phoneVerifiedAt is None

    def test_the_attempt_cap_burns_the_code(self, make):
        h, user = self._sent(make)
        code = h.last_sms_code
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(settings.otp_max_attempts):
            h.post("/verify-otp", {"code": wrong})

        assert h.post("/verify-otp", {"code": code}).status_code == 400
        assert user.phoneVerifiedAt is None

    def test_a_code_sent_to_the_old_number_does_not_verify_the_new_one(self, make):
        h, user = self._sent(make)
        code = h.last_sms_code
        user.phoneE164 = "+9779876543210"
        user.phone = "9876543210"

        assert h.post("/verify-otp", {"code": code}).status_code == 400
        assert user.phoneVerifiedAt is None

    def test_losing_the_race_for_the_number_is_a_conflict(self, make):
        h, user = self._sent(make)
        code = h.last_sms_code
        h.db.user.rows.append(patient(id="patient-2", email="other@test.com"))

        response = h.post("/verify-otp", {"code": code})

        assert response.status_code == 409
        assert response.json()["message"] == "This phone number is already verified on another account"
        assert user.phoneVerifiedAt is None

    def test_a_user_without_a_phone_cannot_verify(self, make):
        user = patient(phone=None, phoneE164=None, phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)

        assert h.post("/verify-otp", {"code": "123456"}).status_code == 400

    def test_the_code_is_required(self, make):
        user = patient(phoneVerifiedAt=None)
        h = make(user)
        h.act_as(user)

        assert h.post("/verify-otp", {}).status_code == 422


# --- sign in and password reset by phone ------------------------------------

FLOWS = [
    pytest.param("/login/send-otp", "login", id="login"),
    pytest.param("/forgot-password", "password_reset", id="reset"),
]

NOT_ELIGIBLE = [
    pytest.param(None, "9812345678", id="unknown"),
    pytest.param(patient(role="THERAPIST", id="t"), "9812345678", id="therapist"),
    pytest.param(patient(role="ADMIN", id="a"), "9812345678", id="admin"),
    pytest.param(patient(phoneVerifiedAt=None), "9812345678", id="unverified"),
    pytest.param(patient(status="REJECTED"), "9812345678", id="suspended"),
    pytest.param(patient(), "not a phone", id="garbage"),
    pytest.param(patient(), "+14155550123", id="foreign"),
    pytest.param(patient(), "014123456", id="landline"),
]


class TestSendByPhone:
    @pytest.mark.parametrize("path, purpose", FLOWS)
    def test_an_eligible_patient_gets_an_sms(self, make, path, purpose):
        user = patient()
        h = make(user)

        response = h.post(path, {"phone": "9812345678"})

        assert response.status_code == 202
        assert response.json() == NEUTRAL_LOGIN
        assert [to for to, _ in h.provider.sent] == ["9812345678"]
        (row,) = h.db.phoneotp.rows
        assert (row.phoneE164, row.purpose, row.userId) == (PHONE, purpose, user.id)
        h.email.assert_not_awaited()

    @pytest.mark.parametrize("raw", ["98 1234 5678", "981-234-5678", "+977 9812345678", "009779812345678", "9779812345678"])
    def test_any_accepted_format_reaches_the_same_number(self, make, raw):
        h = make(patient())

        h.post("/login/send-otp", {"phone": raw})

        assert [to for to, _ in h.provider.sent] == ["9812345678"]

    @pytest.mark.parametrize("path, purpose", FLOWS)
    @pytest.mark.parametrize("user, phone", NOT_ELIGIBLE)
    def test_everyone_else_gets_the_identical_answer_and_nothing_is_sent(
        self, make, path, purpose, user, phone
    ):
        h = make(*([user] if user else []))

        response = h.post(path, {"phone": phone})

        assert (response.status_code, response.json()) == (202, NEUTRAL_LOGIN)
        assert h.provider.sent == [] and h.db.phoneotp.rows == []
        h.email.assert_not_awaited()

    @pytest.mark.parametrize("path", [p.values[0] for p in FLOWS])
    @pytest.mark.parametrize("body", [{}, {"phone": None}, {"phone": 9812345678}, {"phone": ["9812345678"]}])
    def test_a_body_that_is_not_a_string_phone_is_a_normal_422(self, make, path, body):
        h = make(patient())

        assert h.post(path, body).status_code == 422

    @pytest.mark.parametrize("path, purpose", FLOWS)
    def test_a_repeat_inside_the_cooldown_looks_the_same_and_sends_nothing_more(self, make, path, purpose):
        h = make(patient())
        first = h.post(path, {"phone": "9812345678"})

        second = h.post(path, {"phone": "9812345678"})

        assert (second.status_code, second.json()) == (first.status_code, first.json())
        assert len(h.provider.sent) == 1 and len(h.db.phoneotp.rows) == 1

    def test_the_hourly_cap_per_phone_is_neutral_too(self, make):
        h = make(patient())
        for i in range(phone_otp.MAX_CODES_PER_PHONE_PER_HOUR):
            h.db.phoneotp.rows.append(
                phone_otp_row(
                    id=f"o{i}", purpose="password_reset",
                    createdAt=datetime.now(UTC) - timedelta(minutes=10 + i),
                    usedAt=datetime.now(UTC) - timedelta(minutes=5),
                )
            )

        response = h.post("/login/send-otp", {"phone": "9812345678"})

        assert (response.status_code, response.json()) == (202, NEUTRAL_LOGIN)
        assert h.provider.sent == [] and len(h.db.phoneotp.rows) == 5
        h.email.assert_not_awaited()


def _break_sms(h, how):
    if how == "none":
        h.provider.enabled = False
    elif how == "failure":
        h.provider.results = [SendResult(ok=False, code="network")]
    elif how == "monthly_cap":
        h.db.smsmessage.add(costNpr=settings.sms_monthly_cap_npr)
    elif how == "daily_cap":
        for _ in range(settings.sms_daily_cap_count):
            h.db.smsmessage.add(costNpr=0)
    elif how == "unhealthy":
        h.provider.results = [SendResult(ok=False, code="1002", unhealthy=True)]
        send._mark_unhealthy(SendResult(ok=False, code="1002", unhealthy=True))
    elif how == "address_limit":
        for i in range(phone_otp.MAX_SMS_PER_IP_PER_HOUR):
            h.db.smsmessage.add(
                ipHash=phone_otp.hash_ip("testclient"),
                createdAt=datetime.now(UTC) - timedelta(minutes=5 + i),
            )


BROKEN = ["none", "failure", "monthly_cap", "daily_cap", "unhealthy", "address_limit"]


class TestEmailFallback:
    @pytest.mark.parametrize("how", BROKEN)
    @pytest.mark.parametrize("path, purpose", FLOWS)
    def test_when_sms_cannot_go_the_same_code_goes_by_email_and_the_answer_is_unchanged(
        self, make, how, path, purpose
    ):
        user = patient()
        h = make(user)
        _break_sms(h, how)

        response = h.post(path, {"phone": "9812345678"})

        assert (response.status_code, response.json()) == (202, NEUTRAL_LOGIN)
        h.email.assert_awaited_once()
        args = h.email.await_args.args
        assert (args[0], args[1], args[3]) == (user.email, user.name, purpose)
        assert h.db.phoneotp.rows[0].codeHash == phone_otp.hash_code(h.db.phoneotp.rows[0].salt, args[2])

    @pytest.mark.parametrize("how", BROKEN)
    def test_a_code_that_arrived_by_email_signs_in(self, make, how):
        user = patient()
        h = make(user)
        _break_sms(h, how)
        h.post("/login/send-otp", {"phone": "9812345678"})

        response = h.post("/login", {"phone": "9812345678", "code": h.last_email_code})

        assert response.status_code == 200
        assert response.json()["user"]["id"] == user.id

    def test_a_code_that_arrived_by_email_resets_the_password(self, make):
        user = patient(password=hash_password("OldPass#123"))
        h = make(user)
        _break_sms(h, "none")
        h.post("/forgot-password", {"phone": "9812345678"})

        response = h.post(
            "/reset-password",
            {"phone": "9812345678", "code": h.last_email_code, "newPassword": STRONG},
        )

        assert response.status_code == 204
        assert verify_password(STRONG, user.password)


class TestSignInByPhone:
    def _code(self, make, **over):
        user = patient(**over)
        h = make(user)
        h.post("/login/send-otp", {"phone": "9812345678"})
        return h, user, h.last_sms_code

    def test_the_sms_code_signs_in_with_the_login_token_response(self, make):
        h, user, code = self._code(make)

        response = h.post("/login", {"phone": "98 1234 5678", "code": code})

        body = response.json()
        assert response.status_code == 200
        assert body["token_type"] == "bearer"
        claims = decode_access_token(body["access_token"])
        assert claims["sub"] == user.id and claims["role"] == "patient" and claims["ver"] == 0
        assert body["user"]["id"] == user.id and body["user"]["phoneVerified"] is True

    def test_a_code_works_once(self, make):
        h, _, code = self._code(make)
        h.post("/login", {"phone": "9812345678", "code": code})

        response = h.post("/login", {"phone": "9812345678", "code": code})

        assert response.status_code == 400
        assert response.json()["message"] == INVALID_CODE

    def test_a_wrong_code_is_refused(self, make):
        h, _, code = self._code(make)

        response = h.post("/login", {"phone": "9812345678", "code": "000000" if code != "000000" else "111111"})

        assert response.status_code == 400
        assert response.json()["message"] == INVALID_CODE

    def test_the_attempt_cap_burns_the_code(self, make):
        h, _, code = self._code(make)
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(settings.otp_max_attempts):
            h.post("/login", {"phone": "9812345678", "code": wrong})

        assert h.post("/login", {"phone": "9812345678", "code": code}).status_code == 400

    def test_a_newer_code_supersedes_the_older_one(self, make):
        h = make(patient())
        h.db.phoneotp.rows.append(
            phone_otp_row("111111", createdAt=datetime.now(UTC) - timedelta(minutes=10))
        )
        with patch.object(phone_otp, "generate_code", return_value="222222"):
            h.post("/login/send-otp", {"phone": "9812345678"})

        assert h.post("/login", {"phone": "9812345678", "code": "111111"}).status_code == 400
        assert h.post("/login", {"phone": "9812345678", "code": "222222"}).status_code == 200

    def test_a_password_reset_code_cannot_sign_in(self, make):
        user = patient()
        h = make(user)
        h.post("/forgot-password", {"phone": "9812345678"})

        assert h.post("/login", {"phone": "9812345678", "code": h.last_sms_code}).status_code == 400

    def test_an_expired_code_is_refused(self, make):
        h, _, code = self._code(make)
        h.db.phoneotp.rows[0].expiresAt = datetime.now(UTC) - timedelta(seconds=1)

        assert h.post("/login", {"phone": "9812345678", "code": code}).status_code == 400

    @pytest.mark.parametrize("phone", ["0000000000", "not a phone", "+14155550123", "9811111111"])
    def test_unknown_or_invalid_phones_get_the_same_refusal(self, make, phone):
        h, _, code = self._code(make)

        response = h.post("/login", {"phone": phone, "code": code})

        assert response.status_code == 400
        assert response.json()["message"] == INVALID_CODE

    @pytest.mark.parametrize(
        "over", [{"role": "THERAPIST"}, {"role": "ADMIN"}, {"status": "REJECTED"}, {"phoneVerifiedAt": None}]
    )
    def test_ineligible_accounts_never_sign_in_even_with_a_live_code(self, make, over):
        user = patient(**over)
        h = make(user)
        h.db.phoneotp.rows.append(phone_otp_row("123456", userId=user.id))

        response = h.post("/login", {"phone": "9812345678", "code": "123456"})

        assert response.status_code == 400
        assert response.json()["message"] == INVALID_CODE


class TestResetByPhone:
    def _code(self, make):
        user = patient(password=hash_password("OldPass#123"))
        h = make(user)
        h.post("/forgot-password", {"phone": "9812345678"})
        return h, user, h.last_sms_code

    def _reset(self, h, code, password=STRONG, phone="9812345678"):
        return h.post("/reset-password", {"phone": phone, "code": code, "newPassword": password})

    def test_the_code_resets_the_password(self, make):
        h, user, code = self._code(make)

        response = self._reset(h, code)

        assert response.status_code == 204
        assert verify_password(STRONG, user.password)
        assert user.mustChangePassword is False and user.hasPassword is True

    def test_one_code_is_one_reset(self, make):
        h, user, code = self._code(make)
        self._reset(h, code)

        response = self._reset(h, code, password="Another#456a")

        assert response.status_code == 400
        assert response.json()["message"] == INVALID_CODE
        assert verify_password(STRONG, user.password)

    def test_sessions_and_devices_are_purged(self, make):
        h, user, code = self._code(make)
        token = create_access_token(user.id, role="PATIENT", token_version=user.tokenVersion)
        headers = {"Authorization": f"Bearer {token}"}
        assert h.client.get("/api/v1/auth/me", headers=headers).status_code == 200

        self._reset(h, code)

        assert user.tokenVersion == 1
        assert h.client.get("/api/v1/auth/me", headers=headers).status_code == 401
        h.db.devicetoken.delete_many.assert_awaited_once_with(where={"userId": user.id})

    def test_a_weak_password_is_a_422_and_keeps_the_code(self, make):
        h, _, code = self._code(make)

        assert self._reset(h, code, password="weak").status_code == 422
        assert self._reset(h, code).status_code == 204

    def test_reusing_the_current_password_is_a_422_and_keeps_the_code(self, make):
        # SCRUM-86's rule on the SMS route: refused after the code checked out,
        # before it is spent, and without costing another SMS.
        h, user, code = self._code(make)
        sent = len(h.provider.sent)

        response = self._reset(h, code, password="OldPass#123")

        assert response.status_code == 422
        assert response.json()["message"] == REUSE_MESSAGE
        assert verify_password("OldPass#123", user.password) and user.tokenVersion == 0
        assert h.db.phoneotp.rows[0].usedAt is None
        assert h.db.phoneotp.rows[0].attempts == 0
        h.db.devicetoken.delete_many.assert_not_awaited()
        # The same code still works for a different password, and nothing was resent.
        assert self._reset(h, code).status_code == 204
        assert verify_password(STRONG, user.password)
        assert len(h.provider.sent) == sent

    def test_reuse_is_not_revealed_to_someone_without_the_code(self, make):
        h, user, code = self._code(make)
        wrong = "000000" if code != "000000" else "111111"

        response = self._reset(h, wrong, password="OldPass#123")

        assert response.status_code == 400
        assert response.json()["message"] == INVALID_CODE
        assert REUSE_MESSAGE not in response.text
        assert h.db.phoneotp.rows[0].attempts == 1

    def test_reuse_check_is_skipped_for_ineligible_accounts(self, make):
        user = patient(password=hash_password("OldPass#123"), role="THERAPIST")
        h = make(user)
        h.db.phoneotp.rows.append(phone_otp_row("123456", purpose="password_reset", userId=user.id))

        response = self._reset(h, "123456", password="OldPass#123")

        assert response.status_code == 400 and REUSE_MESSAGE not in response.text

    def test_a_wrong_code_is_refused_and_counted(self, make):
        h, user, code = self._code(make)
        wrong = "000000" if code != "000000" else "111111"

        response = self._reset(h, wrong)

        assert response.status_code == 400 and response.json()["message"] == INVALID_CODE
        assert verify_password("OldPass#123", user.password)
        assert h.db.phoneotp.rows[0].attempts == 1

    def test_the_attempt_cap_burns_the_code(self, make):
        h, user, code = self._code(make)
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(settings.otp_max_attempts):
            self._reset(h, wrong)

        assert self._reset(h, code).status_code == 400
        assert verify_password("OldPass#123", user.password)

    def test_a_sign_in_code_cannot_reset(self, make):
        user = patient(password=hash_password("OldPass#123"))
        h = make(user)
        h.post("/login/send-otp", {"phone": "9812345678"})

        assert self._reset(h, h.last_sms_code).status_code == 400
        assert verify_password("OldPass#123", user.password)

    @pytest.mark.parametrize("phone", ["9811111111", "not a phone", "+14155550123"])
    def test_unknown_or_invalid_phones_get_the_same_refusal(self, make, phone):
        h, _, code = self._code(make)

        response = self._reset(h, code, phone=phone)

        assert response.status_code == 400 and response.json()["message"] == INVALID_CODE

    @pytest.mark.parametrize("over", [{"role": "THERAPIST"}, {"role": "ADMIN"}, {"status": "REJECTED"}, {"phoneVerifiedAt": None}])
    def test_ineligible_accounts_never_reset_even_with_a_live_code(self, make, over):
        user = patient(password=hash_password("OldPass#123"), **over)
        h = make(user)
        h.db.phoneotp.rows.append(phone_otp_row("123456", purpose="password_reset", userId=user.id))

        response = self._reset(h, "123456")

        assert response.status_code == 400
        assert verify_password("OldPass#123", user.password)
        assert h.db.phoneotp.rows[0].usedAt is None
