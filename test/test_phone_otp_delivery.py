from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.config import settings
from app.services import phone_otp
from app.services.phone_otp import deliver_otp, issue
from app.services.sms import send
from app.services.sms.base import SendResult
from app.services.sms.none import NoSmsProvider

from .phone_otp_fakes import PHONE, phone_otp_db
from .sms_fakes import FakeSmsProvider

USER = SimpleNamespace(id="patient-1", name="Test Patient", email="patient@test.com")


@pytest.fixture
def provider():
    fake = FakeSmsProvider()
    send.reset_state()
    with patch.object(send, "get_provider", return_value=fake):
        yield fake
    send.reset_state()


@pytest.fixture
def email():
    with patch.object(phone_otp, "send_otp_email", new=AsyncMock()) as sent:
        yield sent


async def _issue(db, purpose="login"):
    return await issue(db, PHONE, purpose, USER.id)


class TestSms:
    async def test_a_sent_code_goes_by_sms_only(self, provider, email):
        db = phone_otp_db()
        issued = await _issue(db)

        channel = await deliver_otp(db, issued.otp, issued.code, allow_email_fallback=True, user=USER)

        assert channel == "sms"
        assert provider.sent == [
            (
                "9812345678",
                f"{issued.code} is your PhysioGhar code. It expires in {settings.otp_expire_minutes} min. Do not share it.",
            )
        ]
        email.assert_not_awaited()

    async def test_the_sms_row_carries_the_key_purpose_user_and_ip_but_not_the_code(self, provider, email):
        db = phone_otp_db()
        issued = await _issue(db, "password_reset")

        await deliver_otp(
            db, issued.otp, issued.code, allow_email_fallback=True, user=USER, ip_hash="iph"
        )

        (row,) = db.smsmessage.rows
        assert row.idempotencyKey == f"otp:{issued.otp.id}"
        assert (row.purpose, row.userId, row.ipHash, row.phoneE164) == (
            "password_reset", USER.id, "iph", PHONE
        )
        assert issued.code not in " ".join(str(v) for v in vars(row).values())

    async def test_delivering_twice_sends_once(self, provider, email):
        db = phone_otp_db()
        issued = await _issue(db)

        await deliver_otp(db, issued.otp, issued.code, allow_email_fallback=True, user=USER)
        await deliver_otp(db, issued.otp, issued.code, allow_email_fallback=True, user=USER)

        assert len(provider.sent) == 1
        email.assert_not_awaited()


class TestEmailFallback:
    async def test_provider_none_sends_the_same_code_by_email(self, email):
        db = phone_otp_db()
        issued = await _issue(db)
        send.reset_state()
        with patch.object(send, "get_provider", return_value=NoSmsProvider()):
            channel = await deliver_otp(
                db, issued.otp, issued.code, allow_email_fallback=True, user=USER
            )

        assert channel == "email"
        email.assert_awaited_once_with(USER.email, USER.name, issued.code, "login")

    @pytest.mark.parametrize("purpose", ["login", "password_reset"])
    async def test_the_email_template_purpose_follows_the_flow(self, provider, email, purpose):
        provider.enabled = False
        db = phone_otp_db()
        issued = await _issue(db, purpose)

        await deliver_otp(db, issued.otp, issued.code, allow_email_fallback=True, user=USER)

        assert email.await_args.args[3] == purpose

    async def test_a_provider_failure_falls_back(self, provider, email):
        provider.results = [SendResult(ok=False, code="network")]
        db = phone_otp_db()
        issued = await _issue(db)

        channel = await deliver_otp(db, issued.otp, issued.code, allow_email_fallback=True, user=USER)

        assert channel == "email"
        assert len(provider.sent) == 1
        email.assert_awaited_once()

    async def test_a_reached_monthly_cap_falls_back(self, provider, email):
        db = phone_otp_db()
        db.smsmessage.add(costNpr=settings.sms_monthly_cap_npr)
        issued = await _issue(db)

        channel = await deliver_otp(db, issued.otp, issued.code, allow_email_fallback=True, user=USER)

        assert channel == "email"
        assert provider.sent == []

    async def test_a_reached_daily_cap_falls_back(self, provider, email):
        db = phone_otp_db()
        for _ in range(settings.sms_daily_cap_count):
            db.smsmessage.add(costNpr=0)
        issued = await _issue(db)

        channel = await deliver_otp(db, issued.otp, issued.code, allow_email_fallback=True, user=USER)

        assert channel == "email"
        assert provider.sent == []

    async def test_the_unhealthy_window_skips_the_provider(self, provider, email):
        provider.results = [SendResult(ok=False, code="1002", unhealthy=True)]
        db = phone_otp_db()
        first = await _issue(db)
        await deliver_otp(db, first.otp, first.code, allow_email_fallback=True, user=USER)
        db.phoneotp.rows.clear()
        second = await _issue(db)

        channel = await deliver_otp(db, second.otp, second.code, allow_email_fallback=True, user=USER)

        assert channel == "email"
        assert len(provider.sent) == 1
        assert email.await_count == 2

    async def test_an_address_over_its_sms_limit_gets_email_instead(self, provider, email):
        db = phone_otp_db()
        for i in range(phone_otp.MAX_SMS_PER_IP_PER_HOUR):
            db.smsmessage.add(ipHash="busy", createdAt=datetime.now(UTC) - timedelta(minutes=5 + i))
        issued = await _issue(db)

        channel = await deliver_otp(
            db, issued.otp, issued.code, allow_email_fallback=True, user=USER, ip_hash="busy"
        )

        assert channel == "email"
        assert provider.sent == []

    async def test_no_email_for_the_account_means_no_delivery(self, provider, email):
        provider.enabled = False
        db = phone_otp_db()
        issued = await _issue(db)

        channel = await deliver_otp(
            db, issued.otp, issued.code, allow_email_fallback=True,
            user=SimpleNamespace(id="x", name="X", email=""),
        )

        assert channel is None
        email.assert_not_awaited()

    async def test_without_fallback_a_failed_sms_is_not_delivered(self, provider, email):
        provider.enabled = False
        db = phone_otp_db()
        issued = await _issue(db, "phone_verify")

        channel = await deliver_otp(db, issued.otp, issued.code, allow_email_fallback=False, user=USER)

        assert channel is None
        email.assert_not_awaited()
