"""One code per target and purpose per cooldown window, however many requests race."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.routers.phone_auth import _send_to_account
from app.services.otp import claim_key, create_otp, verify_otp
from app.services.phone_otp import OtpRefusedError, issue, verify

from .otp_fakes import fake_db
from .phone_otp_fakes import PHONE, phone_otp_db, phone_otp_row, phone_user
from .test_phone_auth import Harness, make  # noqa: F401  (fixture)


async def test_concurrent_issues_respect_the_cooldown():
    db = phone_otp_db()

    async def attempt():
        try:
            await issue(db, PHONE, "login", "patient-1")
            return True
        except OtpRefusedError:
            return False

    results = await asyncio.gather(*(attempt() for _ in range(10)))

    assert sum(results) == 1
    assert len([r for r in db.phoneotp.rows if r.usedAt is None]) == 1


async def test_concurrent_issues_respect_the_hourly_cap():
    used = [
        phone_otp_row(id=f"o{i}", purpose="login", createdAt=datetime.now(UTC) - timedelta(minutes=10 + i),
                      usedAt=datetime.now(UTC) - timedelta(minutes=5))
        for i in range(4)
    ]
    db = phone_otp_db(*used)

    async def attempt():
        try:
            await issue(db, PHONE, "login", "patient-1")
        except OtpRefusedError:
            pass

    await asyncio.gather(*(attempt() for _ in range(10)))

    assert len(db.phoneotp.rows) <= 5


async def test_the_winner_of_a_burst_keeps_a_usable_code():
    db = phone_otp_db()

    async def attempt():
        try:
            return await issue(db, PHONE, "login", "patient-1")
        except OtpRefusedError:
            return None

    issued = [i for i in await asyncio.gather(*(attempt() for _ in range(5))) if i]

    assert len(issued) == 1
    assert await verify(db, PHONE, "login", issued[0].code, "patient-1")


async def test_a_lost_claim_is_reported_as_a_cooldown():
    db = phone_otp_db()
    results = await asyncio.gather(*(issue(db, PHONE, "login", None) for _ in range(2)), return_exceptions=True)

    (refused,) = [r for r in results if isinstance(r, OtpRefusedError)]

    assert type(refused).__name__ == "OtpCooldownError"
    assert refused.resend_after > 0


async def test_unauthenticated_burst_sends_one_sms_not_ten(make):  # noqa: F811
    h = make(phone_user())

    await asyncio.gather(*(_send_to_account(h.db, "9812345678", "login", None) for _ in range(10)))

    assert len(h.provider.sent) == 1


def test_the_claim_changes_with_target_purpose_and_window():
    start = datetime(2026, 11, 8, 6, 0, 0, tzinfo=UTC)
    key = claim_key("a@test.com", "login", start)

    assert key == claim_key("a@test.com", "login", start + timedelta(seconds=1))
    assert key != claim_key("a@test.com", "login", start + timedelta(hours=1))
    assert key != claim_key("a@test.com", "password_reset", start)
    assert key != claim_key("b@test.com", "login", start)


async def test_the_winner_of_an_email_burst_keeps_a_usable_code():
    db = fake_db()
    results = await asyncio.gather(*(create_otp(db, "patient@test.com", "T", "login") for _ in range(5)))

    (winner,) = [r for r in results if r["created"]]

    assert await verify_otp(db, "patient@test.com", winner["code"], "login")


async def test_concurrent_email_code_requests_respect_the_cooldown():
    db = fake_db()
    results = await asyncio.gather(*(create_otp(db, "patient@test.com", "T", "login") for _ in range(10)))

    assert sum(1 for r in results if r["created"]) == 1


def test_formatting_variants_share_one_cooldown(make):  # noqa: F811
    h = make(phone_user())

    for raw in ["9812345678", "+9779812345678", "009779812345678", "98 1234 5678", "09812345678"]:
        h.post("/login/send-otp", json={"phone": raw})

    assert len(h.provider.sent) == 1


@pytest.mark.parametrize(
    "user",
    [None, phone_user(role="THERAPIST"), phone_user(role="ADMIN"), phone_user(status="REJECTED"),
     phone_user(phoneVerifiedAt=None)],
)
def test_unauthenticated_answers_are_identical(make, user):  # noqa: F811
    h = make(*([user] if user else []))
    reference = Harness(phone_user())
    baseline = reference.post("/login/send-otp", json={"phone": "9899999999"})

    r = h.post("/login/send-otp", json={"phone": "9812345678"})

    assert (r.status_code, r.json(), dict(r.headers).keys()) == (
        baseline.status_code, baseline.json(), dict(baseline.headers).keys())
    if user is not None:
        assert h.provider.sent == []
