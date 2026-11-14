import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta

import pytest

from app import clock
from app.config import settings
from app.services.sms import send as sms_send
from app.services.sms.base import SendResult
from app.services.sms.send import (
    HEALTH_WINDOW,
    SmsOutcome,
    credits_status,
    month_usage,
    render_otp_text,
    send_sms,
    sms_segments,
)
from test.sms_fakes import FakeSmsProvider, sms_db

PHONE = "+9779841234567"
NOW_NEPAL = datetime(2026, 11, 7, 3, 0)  # 2026-11-06 21:15 UTC
DAY_START_UTC = datetime(2026, 11, 6, 18, 15, tzinfo=UTC)
MONTH_START_UTC = datetime(2026, 10, 31, 18, 15, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def provider(monkeypatch):
    fake = FakeSmsProvider()
    monkeypatch.setattr(sms_send, "get_provider", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def fixed_state(monkeypatch):
    monkeypatch.setattr(settings, "sms_cost_per_sms_npr", 2.0)
    monkeypatch.setattr(settings, "sms_daily_cap_count", 500)
    monkeypatch.setattr(settings, "sms_monthly_cap_npr", 5000)
    monkeypatch.setattr(clock, "nepal_now", lambda: NOW_NEPAL)
    fake_clock = Clock()
    monkeypatch.setattr(sms_send, "_clock", fake_clock)
    sms_send.reset_state()
    yield fake_clock
    sms_send.reset_state()


async def send(db, key="k1", phone=PHONE, text="123456 is your code", **kw):
    return await send_sms(
        db, phone_e164=phone, purpose="LOGIN", text=text, idempotency_key=key, **kw
    )


class TestSegments:
    def test_gsm7_up_to_160_is_one_segment(self):
        assert sms_segments("a" * 160) == 1
        assert sms_segments("a" * 161) == 2
        assert sms_segments("a" * 306) == 2
        assert sms_segments("a" * 307) == 3

    def test_gsm7_extension_characters_take_two_septets(self):
        assert sms_segments("\u20ac" * 80) == 1
        assert sms_segments("\u20ac" * 81) == 2

    def test_non_gsm7_is_ucs2_70_and_67(self):
        text = "\u0928"
        assert sms_segments(text * 70) == 1
        assert sms_segments(text * 71) == 2
        assert sms_segments(text * 134) == 2
        assert sms_segments(text * 135) == 3

    def test_one_non_gsm_character_makes_the_whole_text_ucs2(self):
        assert sms_segments("a" * 69 + "\u0928") == 1
        assert sms_segments("a" * 70 + "\u0928") == 2

    def test_astral_characters_count_as_two_ucs2_units(self):
        assert sms_segments("\U0001f600" * 35) == 1
        assert sms_segments("\U0001f600" * 36) == 2


class TestRenderOtpText:
    def test_copy_matches_the_contract(self):
        assert (
            render_otp_text("123456", 5)
            == "123456 is your PhysioGhar code. It expires in 5 min. Do not share it."
        )

    def test_gsm7_only_and_one_segment_for_every_expiry(self):
        for minutes in range(1, 100):
            text = render_otp_text("000000", minutes)
            assert text.isascii()
            assert len(text) <= 160
            assert sms_segments(text) == 1
            assert not re.search(r"[^ -~]", text)


class TestSend:
    async def test_sent_records_row_without_code_or_text(self, provider):
        db = sms_db()
        outcome = await send(db, text="765432 is your code", user_id="u1", ip_hash="iphash")
        assert outcome == SmsOutcome("sent", None)
        assert provider.sent == [("9841234567", "765432 is your code")]
        (row,) = db.smsmessage.rows
        assert (row.status, row.provider, row.providerCode) == ("sent", "fake", "200")
        assert (row.phoneE164, row.purpose, row.userId) == (PHONE, "LOGIN", "u1")
        assert (row.ipHash, row.idempotencyKey) == ("iphash", "k1")
        assert (row.segments, row.costNpr) == (1, 2.0)
        assert "765432" not in repr(row.__dict__)
        assert "is your code" not in repr(row.__dict__)

    async def test_cost_is_segments_times_unit_cost(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_cost_per_sms_npr", 1.5)
        db = sms_db()
        await send(db, text="a" * 200)
        (row,) = db.smsmessage.rows
        assert (row.segments, row.costNpr) == (2, 3.0)

    async def test_provider_failure_is_recorded_with_code_and_error(self, provider):
        provider.results = [SendResult(ok=False, code="1007", message="invalid receiver")]
        db = sms_db()
        outcome = await send(db)
        assert outcome == SmsOutcome("failed", "1007")
        (row,) = db.smsmessage.rows
        assert (row.status, row.providerCode, row.error) == ("failed", "1007", "invalid receiver")
        assert row.costNpr == 0

    async def test_network_failure_is_failed(self, provider):
        provider.results = [SendResult(ok=False, code="network", message="ReadTimeout")]
        assert await send(sms_db()) == SmsOutcome("failed", "network")

    async def test_provider_that_raises_is_failed_not_raised(self, provider):
        async def boom(to, text):
            raise RuntimeError("bug")

        provider.send = boom
        db = sms_db()
        assert await send(db) == SmsOutcome("failed", "error")
        assert db.smsmessage.rows[0].status == "failed"


class TestIdempotency:
    async def test_same_key_returns_recorded_outcome_without_calling_provider(self, provider):
        db = sms_db()
        first = await send(db)
        second = await send(db)
        assert first == second == SmsOutcome("sent", None)
        assert len(provider.sent) == 1
        assert len(db.smsmessage.rows) == 1

    async def test_recorded_failure_is_returned_not_retried(self, provider):
        provider.results = [SendResult(ok=False, code="1011", message="x")]
        db = sms_db()
        await send(db)
        assert await send(db) == SmsOutcome("failed", "1011")
        assert len(provider.sent) == 1

    async def test_recorded_skip_is_returned(self, provider):
        db = sms_db()
        await send(db, phone="+14155550100")
        assert await send(db, phone="+14155550100") == SmsOutcome("skipped", "non_nepal")

    async def test_different_keys_send_twice(self, provider):
        db = sms_db()
        await send(db, key="a")
        await send(db, key="b")
        assert len(provider.sent) == 2

    async def test_concurrent_sends_with_one_key_call_the_provider_once(self, provider):
        db = sms_db()
        first, second = await asyncio.gather(send(db), send(db))
        assert len(provider.sent) == 1
        assert len(db.smsmessage.rows) == 1
        assert {first.status, second.status} <= {"sent", "failed"}
        assert "sent" in {first.status, second.status}


class TestSkips:
    async def test_disabled_provider(self, provider):
        provider.enabled = False
        db = sms_db()
        assert await send(db) == SmsOutcome("skipped", "disabled")
        assert provider.sent == []
        (row,) = db.smsmessage.rows
        assert (row.status, row.error, row.costNpr) == ("skipped", "disabled", 0)

    @pytest.mark.parametrize(
        "phone", ["+14155550100", "+9779741234567x", "9841234567", "+97714123456", ""]
    )
    async def test_non_nepal_numbers_never_reach_the_provider(self, provider, phone):
        db = sms_db()
        assert await send(db, phone=phone) == SmsOutcome("skipped", "non_nepal")
        assert provider.sent == []
        assert db.smsmessage.rows[0].costNpr == 0

    async def test_disabled_wins_over_non_nepal(self, provider):
        provider.enabled = False
        assert await send(sms_db(), phone="+14155550100") == SmsOutcome("skipped", "disabled")


class TestHealthWindow:
    async def test_unhealthy_result_skips_following_sends_for_five_minutes(
        self, provider, fixed_state, caplog
    ):
        assert HEALTH_WINDOW == timedelta(minutes=5)
        provider.results = [
            SendResult(ok=False, code="1012", message="no credits", unhealthy=True)
        ]
        db = sms_db()
        with caplog.at_level(logging.ERROR):
            assert await send(db, key="a") == SmsOutcome("failed", "1012")
            assert await send(db, key="b") == SmsOutcome("skipped", "unhealthy")
            fixed_state.now += 299
            assert await send(db, key="c") == SmsOutcome("skipped", "unhealthy")
        assert len(provider.sent) == 1
        assert [r.levelno for r in caplog.records] == [logging.ERROR]
        assert "1012" in caplog.text
        assert "9841234567" not in caplog.text

    async def test_window_expires_and_provider_is_tried_again(self, provider, fixed_state):
        provider.results = [SendResult(ok=False, code="1012", message="x", unhealthy=True)]
        db = sms_db()
        await send(db, key="a")
        fixed_state.now += 301
        assert await send(db, key="b") == SmsOutcome("sent", None)
        assert len(provider.sent) == 2

    async def test_error_is_logged_once_per_window(self, provider, fixed_state, caplog):
        provider.results = [
            SendResult(ok=False, code="1002", message="invalid token", unhealthy=True),
            SendResult(ok=False, code="1002", message="invalid token", unhealthy=True),
        ]
        db = sms_db()
        with caplog.at_level(logging.ERROR):
            await send(db, key="a")
            fixed_state.now += 301
            await send(db, key="b")
        assert len(caplog.records) == 2

    async def test_ordinary_failure_does_not_open_the_window(self, provider):
        provider.results = [SendResult(ok=False, code="network", message="ReadTimeout")]
        db = sms_db()
        await send(db, key="a")
        assert await send(db, key="b") == SmsOutcome("sent", None)


class TestDailyCap:
    async def test_cap_reached_skips(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_daily_cap_count", 2)
        db = sms_db()
        db.smsmessage.add(createdAt=DAY_START_UTC + timedelta(minutes=1))
        db.smsmessage.add(createdAt=DAY_START_UTC + timedelta(hours=1))
        assert await send(db) == SmsOutcome("skipped", "daily_cap")
        assert provider.sent == []
        assert db.smsmessage.rows[-1].error == "daily_cap"

    async def test_day_is_the_nepal_day(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_daily_cap_count", 1)
        db = sms_db()
        db.smsmessage.add(createdAt=DAY_START_UTC - timedelta(minutes=1))
        assert await send(db) == SmsOutcome("sent", None)

    async def test_only_sent_rows_count(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_daily_cap_count", 1)
        db = sms_db()
        db.smsmessage.add(status="failed", createdAt=DAY_START_UTC + timedelta(minutes=1))
        db.smsmessage.add(status="skipped", createdAt=DAY_START_UTC + timedelta(minutes=1))
        assert await send(db) == SmsOutcome("sent", None)


class TestMonthlyCap:
    async def test_spend_plus_this_message_over_cap_skips(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_monthly_cap_npr", 10)
        db = sms_db()
        db.smsmessage.add(costNpr=9.0, createdAt=MONTH_START_UTC + timedelta(days=3))
        assert await send(db) == SmsOutcome("skipped", "monthly_cap")
        assert provider.sent == []

    async def test_spend_exactly_at_cap_after_this_message_is_allowed(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_monthly_cap_npr", 10)
        db = sms_db()
        db.smsmessage.add(costNpr=8.0, createdAt=MONTH_START_UTC + timedelta(days=3))
        assert await send(db) == SmsOutcome("sent", None)

    async def test_month_is_the_nepal_month(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_monthly_cap_npr", 2)
        db = sms_db()
        db.smsmessage.add(costNpr=100.0, createdAt=MONTH_START_UTC - timedelta(minutes=1))
        assert await send(db) == SmsOutcome("sent", None)

    async def test_daily_cap_is_checked_before_monthly(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_daily_cap_count", 1)
        monkeypatch.setattr(settings, "sms_monthly_cap_npr", 1)
        db = sms_db()
        db.smsmessage.add(createdAt=DAY_START_UTC + timedelta(hours=1))
        assert await send(db) == SmsOutcome("skipped", "daily_cap")


class TestAmbiguousFailuresCount:
    """A timeout may have been delivered and billed, so a `network` failure counts
    against both caps at the estimated cost; any other failure does not."""

    @staticmethod
    def timeouts(provider, n=20):
        provider.results = [SendResult(ok=False, code="network", message="ReadTimeout")] * n

    async def test_timeouts_count_toward_the_daily_cap(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_daily_cap_count", 2)
        self.timeouts(provider)
        db = sms_db()

        outcomes = [await send(db, key=f"k{i}") for i in range(10)]

        assert len(provider.sent) == 2
        assert outcomes[2:] == [SmsOutcome("skipped", "daily_cap")] * 8

    async def test_timeouts_count_toward_the_monthly_spend_at_the_estimated_cost(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_monthly_cap_npr", 6)
        self.timeouts(provider)
        db = sms_db()

        outcomes = [await send(db, key=f"k{i}") for i in range(5)]

        assert len(provider.sent) == 3
        assert outcomes[3:] == [SmsOutcome("skipped", "monthly_cap")] * 2

    async def test_other_failures_do_not_count(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_daily_cap_count", 1)
        provider.results = [SendResult(ok=False, code="1010", message="rejected")]
        db = sms_db()

        await send(db, key="a")

        assert await send(db, key="b") == SmsOutcome("sent", None)

    async def test_yesterdays_timeouts_do_not_count(self, provider, monkeypatch):
        monkeypatch.setattr(settings, "sms_daily_cap_count", 1)
        db = sms_db()
        db.smsmessage.add(status="failed", providerCode="network", costNpr=0, createdAt=DAY_START_UTC - timedelta(minutes=1))

        assert await send(db) == SmsOutcome("sent", None)

    async def test_month_usage_adds_the_estimate_but_counts_only_sent_messages(self):
        db = sms_db()
        db.smsmessage.add(costNpr=2.0, createdAt=MONTH_START_UTC + timedelta(days=1))
        db.smsmessage.add(status="failed", providerCode="network", segments=2, costNpr=0, createdAt=MONTH_START_UTC + timedelta(days=2))
        db.smsmessage.add(status="failed", providerCode="network", segments=1, costNpr=0, createdAt=MONTH_START_UTC - timedelta(days=1))
        db.smsmessage.add(status="failed", providerCode="1010", segments=1, costNpr=0, createdAt=MONTH_START_UTC + timedelta(days=2))

        usage = await month_usage(db)

        assert (usage.count, usage.spend_npr) == (1, 2.0 + 2 * settings.sms_cost_per_sms_npr)


class TestUsage:
    async def test_month_usage_counts_sent_rows_in_the_month(self):
        db = sms_db()
        db.smsmessage.add(costNpr=2.0, createdAt=MONTH_START_UTC + timedelta(days=1))
        db.smsmessage.add(costNpr=4.0, createdAt=MONTH_START_UTC + timedelta(days=2))
        db.smsmessage.add(status="failed", createdAt=MONTH_START_UTC + timedelta(days=2))
        db.smsmessage.add(costNpr=50.0, createdAt=MONTH_START_UTC - timedelta(days=1))
        usage = await month_usage(db)
        assert (usage.count, usage.spend_npr) == (2, 6.0)

    async def test_month_usage_empty(self):
        usage = await month_usage(sms_db())
        assert (usage.count, usage.spend_npr) == (0, 0.0)

    async def test_credits_status_reports_live_credits(self, provider):
        provider.credit_value = 42.0
        status = await credits_status()
        assert (status.provider, status.enabled, status.credits_available) == ("fake", True, 42.0)

    async def test_credits_status_skips_the_call_when_disabled(self, provider):
        provider.enabled = False
        status = await credits_status()
        assert (status.enabled, status.credits_available) == (False, None)
        assert provider.credit_calls == 0
