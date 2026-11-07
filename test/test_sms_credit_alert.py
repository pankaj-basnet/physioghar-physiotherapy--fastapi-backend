import asyncio
import logging

import pytest

from app.config import settings
from app.services.sms import credit_alert
from app.services.sms import send as sms_send
from test.sms_fakes import FakeSmsProvider, sms_db


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake_clock = Clock()
    monkeypatch.setattr(credit_alert, "_clock", fake_clock)
    monkeypatch.setattr(settings, "sms_low_credit_threshold", 50)
    credit_alert.reset_state()
    yield fake_clock
    credit_alert.reset_state()


async def test_low_credits_log_one_error(clock, caplog):
    provider = FakeSmsProvider(credits=10)
    with caplog.at_level(logging.ERROR):
        await credit_alert.check_low_credit(provider)
    assert [r.levelno for r in caplog.records] == [logging.ERROR]
    assert "10" in caplog.text
    assert "50" in caplog.text


@pytest.mark.parametrize("credits", [50, 51, 5000, None])
async def test_enough_or_unknown_credits_log_nothing(clock, caplog, credits):
    with caplog.at_level(logging.DEBUG):
        await credit_alert.check_low_credit(FakeSmsProvider(credits=credits))
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_checks_the_provider_at_most_once_per_ten_minutes(clock):
    provider = FakeSmsProvider(credits=500)
    await credit_alert.check_low_credit(provider)
    clock.now += 599
    await credit_alert.check_low_credit(provider)
    assert provider.credit_calls == 1
    clock.now += 2
    await credit_alert.check_low_credit(provider)
    assert provider.credit_calls == 2


async def test_logs_at_most_one_error_per_hour(clock, caplog):
    provider = FakeSmsProvider(credits=1)
    with caplog.at_level(logging.ERROR):
        for _ in range(7):  # every 10 minutes and a second, for 70 minutes
            await credit_alert.check_low_credit(provider)
            clock.now += 601
    assert provider.credit_calls == 7
    assert len(caplog.records) == 2


async def test_concurrent_calls_make_one_provider_call(clock):
    provider = FakeSmsProvider(credits=500)
    await asyncio.gather(*(credit_alert.check_low_credit(provider) for _ in range(5)))
    assert provider.credit_calls == 1


async def test_a_failing_credit_check_never_raises(clock, caplog):
    provider = FakeSmsProvider()

    async def boom():
        raise RuntimeError("down")

    provider.credits = boom
    with caplog.at_level(logging.ERROR):
        await credit_alert._run(provider)
    assert "credit check" in caplog.text


class TestFromSend:
    @pytest.fixture(autouse=True)
    def wiring(self, monkeypatch, clock):
        self.provider = FakeSmsProvider(credits=1)
        monkeypatch.setattr(sms_send, "get_provider", lambda: self.provider)
        sms_send.reset_state()

    async def drain(self):
        await asyncio.gather(*credit_alert._pending)

    async def test_successful_send_triggers_the_check(self, caplog):
        with caplog.at_level(logging.ERROR):
            await sms_send.send_sms(
                sms_db(), phone_e164="+9779841234567", purpose="LOGIN",
                text="x", idempotency_key="k1",
            )  # fmt: skip
            await self.drain()
        assert self.provider.credit_calls == 1
        assert "credits" in caplog.text

    async def test_failed_or_skipped_send_does_not(self):
        db = sms_db()
        self.provider.enabled = False
        await sms_send.send_sms(
            db, phone_e164="+9779841234567", purpose="LOGIN", text="x", idempotency_key="k1"
        )
        await self.drain()
        assert self.provider.credit_calls == 0
