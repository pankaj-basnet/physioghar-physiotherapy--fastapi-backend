import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from app.config import settings
from app.services.otp import hash_code
from app.services.phone_otp import (
    MAX_SMS_PER_IP_PER_HOUR,
    OtpCooldownError,
    OtpLimitError,
    hash_ip,
    ip_limit_wait,
    issue,
    verify,
)

from .phone_otp_fakes import PHONE, phone_otp_db, phone_otp_row

NOW = datetime.now(UTC)
OLD = NOW - timedelta(minutes=30)


def _past(minutes: int) -> datetime:
    return datetime.now(UTC) - timedelta(minutes=minutes)


class TestIssue:
    async def test_stores_a_salted_hash_never_the_code(self):
        db = phone_otp_db()

        issued = await issue(db, PHONE, "login", "patient-1")

        assert len(issued.code) == settings.otp_length and issued.code.isdigit()
        row = db.phoneotp.rows[0]
        assert row.codeHash == hash_code(row.salt, issued.code)
        assert issued.code not in vars(row).values()
        assert row.phoneE164 == PHONE and row.userId == "patient-1" and row.purpose == "login"

    async def test_expires_after_the_configured_minutes(self):
        db = phone_otp_db()

        issued = await issue(db, PHONE, "login", "patient-1")

        lifetime = issued.otp.expiresAt - datetime.now(UTC)
        assert timedelta(minutes=settings.otp_expire_minutes - 1) < lifetime
        assert lifetime <= timedelta(minutes=settings.otp_expire_minutes)

    async def test_a_new_code_supersedes_older_unused_ones(self):
        old = phone_otp_row("111111", createdAt=_past(10))
        db = phone_otp_db(old)

        issued = await issue(db, PHONE, "login", "patient-1")

        assert await verify(db, PHONE, "login", "111111", "patient-1") is False
        assert await verify(db, PHONE, "login", issued.code, "patient-1") is True

    async def test_other_purposes_keep_their_codes(self):
        reset = phone_otp_row("222222", purpose="password_reset", createdAt=_past(10))
        db = phone_otp_db(reset)

        await issue(db, PHONE, "login", "patient-1")

        assert await verify(db, PHONE, "password_reset", "222222", "patient-1") is True

    async def test_cooldown_refuses_and_says_how_long(self):
        db = phone_otp_db(phone_otp_row(createdAt=_past(1)))

        with pytest.raises(OtpCooldownError) as refused:
            await issue(db, PHONE, "login", "patient-1")

        assert 0 < refused.value.resend_after <= settings.otp_resend_cooldown_seconds - 55
        assert len(db.phoneotp.rows) == 1

    async def test_cooldown_ends(self):
        db = phone_otp_db(phone_otp_row(createdAt=_past(3)))

        await issue(db, PHONE, "login", "patient-1")

        assert len(db.phoneotp.rows) == 2

    async def test_a_spent_code_does_not_hold_the_cooldown(self):
        db = phone_otp_db(phone_otp_row(createdAt=_past(1), usedAt=_past(1)))

        await issue(db, PHONE, "login", "patient-1")

        assert len(db.phoneotp.rows) == 2

    async def test_cooldown_is_per_phone_and_purpose(self):
        db = phone_otp_db(phone_otp_row(createdAt=_past(1)))

        await issue(db, PHONE, "password_reset", "patient-1")
        await issue(db, "+9779811111111", "login", "patient-2")

        assert len(db.phoneotp.rows) == 3

    async def test_five_codes_an_hour_per_phone(self):
        used = [
            phone_otp_row(id=f"o{i}", createdAt=_past(10 + i), usedAt=_past(5), purpose="login")
            for i in range(5)
        ]
        db = phone_otp_db(*used)

        with pytest.raises(OtpLimitError) as refused:
            await issue(db, PHONE, "password_reset", "patient-1")

        # The oldest code (14 minutes old) leaves the window in 46 minutes.
        assert 45 * 60 <= refused.value.resend_after <= 46 * 60

    async def test_codes_older_than_an_hour_do_not_count(self):
        used = [
            phone_otp_row(id=f"o{i}", createdAt=_past(61 + i), usedAt=_past(60))
            for i in range(5)
        ]
        db = phone_otp_db(*used)

        await issue(db, PHONE, "login", "patient-1")

        assert len(db.phoneotp.rows) == 6

    async def test_other_phones_do_not_share_the_cap(self):
        used = [phone_otp_row(id=f"o{i}", createdAt=_past(10 + i), usedAt=_past(5)) for i in range(5)]
        db = phone_otp_db(*used)

        await issue(db, "+9779811111111", "login", "patient-2")

        assert len(db.phoneotp.rows) == 6

    async def test_three_verification_codes_an_hour_per_user(self):
        # Three different numbers, so only the per-user cap can refuse the fourth.
        used = [
            phone_otp_row(
                id=f"o{i}", phoneE164=f"+977981111111{i}", purpose="phone_verify",
                createdAt=_past(10 + i), usedAt=_past(5),
            )
            for i in range(3)
        ]
        db = phone_otp_db(*used)

        with pytest.raises(OtpLimitError):
            await issue(db, PHONE, "phone_verify", "patient-1")

    async def test_the_per_user_cap_is_for_verification_only(self):
        used = [
            phone_otp_row(
                id=f"o{i}", phoneE164=f"+977981111111{i}", purpose="phone_verify",
                createdAt=_past(10 + i), usedAt=_past(5),
            )
            for i in range(3)
        ]
        db = phone_otp_db(*used)

        await issue(db, PHONE, "login", "patient-1")

        assert len(db.phoneotp.rows) == 4

    async def test_expired_rows_older_than_a_day_are_deleted_on_issue(self):
        ancient = phone_otp_row(
            id="ancient", createdAt=NOW - timedelta(days=3),
            expiresAt=NOW - timedelta(days=3, minutes=-5),
        )
        recent = phone_otp_row(
            id="recent", phoneE164="+9779811111111", createdAt=NOW - timedelta(hours=3),
            expiresAt=NOW - timedelta(hours=3, minutes=-5),
        )
        db = phone_otp_db(ancient, recent)

        await issue(db, PHONE, "login", "patient-1")

        assert {r.id for r in db.phoneotp.rows} >= {"recent"}
        assert "ancient" not in {r.id for r in db.phoneotp.rows}

    async def test_user_id_may_be_absent(self):
        db = phone_otp_db()

        await issue(db, PHONE, "login", None)

        assert db.phoneotp.rows[0].userId is None


class TestVerify:
    async def test_right_code_passes_once(self):
        db = phone_otp_db(phone_otp_row("123456"))

        assert await verify(db, PHONE, "login", "123456", "patient-1") is True
        assert await verify(db, PHONE, "login", "123456", "patient-1") is False

    async def test_a_code_is_valid_only_for_the_account_it_was_issued_to(self):
        db = phone_otp_db(phone_otp_row("123456", userId="patient-1"))

        assert await verify(db, PHONE, "login", "123456", "patient-2") is False
        assert await verify(db, PHONE, "login", "000000", "patient-2") is False

        assert db.phoneotp.rows[0].attempts == 0
        assert await verify(db, PHONE, "login", "123456", "patient-1") is True

    async def test_wrong_code_fails_and_counts_an_attempt(self):
        db = phone_otp_db(phone_otp_row("123456"))

        assert await verify(db, PHONE, "login", "000000", "patient-1") is False

        assert db.phoneotp.rows[0].attempts == 1

    async def test_the_attempt_cap_burns_the_code(self):
        db = phone_otp_db(phone_otp_row("123456"))

        for _ in range(settings.otp_max_attempts):
            assert await verify(db, PHONE, "login", "000000", "patient-1") is False

        assert await verify(db, PHONE, "login", "123456", "patient-1") is False
        assert db.phoneotp.rows[0].attempts == settings.otp_max_attempts

    async def test_expired_code_fails(self):
        db = phone_otp_db(phone_otp_row("123456", expiresAt=_past(1)))

        assert await verify(db, PHONE, "login", "123456", "patient-1") is False

    async def test_purpose_and_phone_must_match(self):
        db = phone_otp_db(phone_otp_row("123456", purpose="login"))

        assert await verify(db, PHONE, "password_reset", "123456", "patient-1") is False
        assert await verify(db, "+9779811111111", "login", "123456", "patient-1") is False

    async def test_no_code_at_all_fails(self):
        assert await verify(phone_otp_db(), PHONE, "login", "123456", "patient-1") is False

    async def test_non_ascii_digits_are_just_a_wrong_code(self):
        db = phone_otp_db(phone_otp_row("123456"))

        assert await verify(db, PHONE, "login", "\u0661\u0662\u0663\u0664\u0665\u0666", "patient-1") is False

    async def test_concurrent_requests_cannot_spend_one_code_twice(self):
        db = phone_otp_db(phone_otp_row("123456"))

        results = await asyncio.gather(*(verify(db, PHONE, "login", "123456", "patient-1") for _ in range(10)))

        assert results.count(True) == 1

    async def test_concurrent_guesses_cannot_exceed_the_attempt_cap(self):
        db = phone_otp_db(phone_otp_row("123456"))

        await asyncio.gather(*(verify(db, PHONE, "login", "000000", "patient-1") for _ in range(20)))

        assert db.phoneotp.rows[0].attempts == settings.otp_max_attempts
        assert await verify(db, PHONE, "login", "123456", "patient-1") is False

    async def test_a_row_without_a_salt_never_verifies(self):
        db = phone_otp_db(phone_otp_row("123456", salt=None))

        assert await verify(db, PHONE, "login", "123456", "patient-1") is False


class TestIpLimit:
    async def test_ten_sends_an_hour_per_ip(self):
        db = phone_otp_db()
        for i in range(MAX_SMS_PER_IP_PER_HOUR):
            db.smsmessage.add(ipHash="h", createdAt=_past(20 + i))

        wait = await ip_limit_wait(db, "h")

        # The oldest send is 20 + cap - 1 minutes old and leaves the window after the rest.
        left = 60 - (20 + MAX_SMS_PER_IP_PER_HOUR - 1)
        assert left * 60 <= wait <= (left + 1) * 60

    async def test_the_cap_is_thirty_an_hour(self):
        assert MAX_SMS_PER_IP_PER_HOUR == 30

    async def test_below_the_cap_is_no_wait(self):
        db = phone_otp_db()
        for _ in range(MAX_SMS_PER_IP_PER_HOUR - 1):
            db.smsmessage.add(ipHash="h", createdAt=_past(20))

        assert await ip_limit_wait(db, "h") == 0

    async def test_other_ips_skipped_rows_and_old_rows_do_not_count(self):
        db = phone_otp_db()
        for _ in range(MAX_SMS_PER_IP_PER_HOUR):
            db.smsmessage.add(ipHash="other", createdAt=_past(5))
            db.smsmessage.add(ipHash="h", createdAt=_past(5), status="skipped")
            db.smsmessage.add(ipHash="h", createdAt=_past(90))
        for _ in range(MAX_SMS_PER_IP_PER_HOUR - 1):
            db.smsmessage.add(ipHash="h", createdAt=_past(5))

        assert await ip_limit_wait(db, "h") == 0

    async def test_no_ip_is_no_limit(self):
        assert await ip_limit_wait(phone_otp_db(), None) == 0


class TestHashIp:
    def test_stable_and_not_the_address(self):
        assert hash_ip("203.0.113.9") == hash_ip("203.0.113.9")
        assert hash_ip("203.0.113.9") != hash_ip("203.0.113.10")
        assert "203" not in hash_ip("203.0.113.9")
