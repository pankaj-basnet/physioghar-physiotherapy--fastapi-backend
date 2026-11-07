import asyncio
from datetime import datetime, timedelta, timezone

from app.config import settings
from app.services.otp import (
    create_otp,
    find_verified_otp,
    redeem_verified_otp,
    verify_otp,
)

from .otp_fakes import fake_db, hash_code, otp_row

EMAIL = "patient@test.com"


class TestCodeStorage:
    async def test_create_stores_a_salted_hash_never_the_code(self, mock_db):
        mock_db.emailverification.find_first.return_value = None

        result = await create_otp(mock_db, email=EMAIL, purpose="login")

        stored = mock_db.emailverification.create.await_args.kwargs["data"]
        assert stored["salt"]
        assert stored["code"] == hash_code(result["code"], stored["salt"])
        assert result["code"] not in stored.values()

    async def test_two_codes_for_the_same_digits_get_different_salts(self, mock_db):
        mock_db.emailverification.find_first.return_value = None

        await create_otp(mock_db, email=EMAIL, purpose="login")
        await create_otp(mock_db, email=EMAIL, purpose="login")

        salts = [
            c.kwargs["data"]["salt"]
            for c in mock_db.emailverification.create.await_args_list
        ]
        assert salts[0] != salts[1]

    async def test_verify_accepts_the_right_code(self, mock_db):
        mock_db.emailverification.find_first.return_value = otp_row("123456")

        assert await verify_otp(mock_db, EMAIL, "123456", purpose="login") is True

    async def test_verify_rejects_a_wrong_code(self, mock_db):
        mock_db.emailverification.find_first.return_value = otp_row("123456")

        assert await verify_otp(mock_db, EMAIL, "000000", purpose="login") is False

    async def test_a_row_without_a_salt_never_verifies(self, mock_db):
        mock_db.emailverification.find_first.return_value = otp_row(
            "123456", salt=None, hashed=False
        )

        assert await verify_otp(mock_db, EMAIL, "123456", purpose="login") is False

    async def test_non_ascii_input_is_just_a_wrong_code(self, mock_db):
        mock_db.emailverification.find_first.return_value = otp_row("123456")

        assert await verify_otp(mock_db, EMAIL, "١٢٣٤٥٦", purpose="login") is False


class TestConcurrentSubmissions:
    async def test_two_correct_submissions_do_not_both_succeed(self):
        db = fake_db(otp_row("123456"))

        results = await asyncio.gather(
            verify_otp(db, EMAIL, "123456", purpose="login"),
            verify_otp(db, EMAIL, "123456", purpose="login"),
        )

        assert sorted(results) == [False, True]

    async def test_concurrent_wrong_guesses_are_all_counted(self):
        db = fake_db(otp_row("123456"))
        guesses = settings.otp_max_attempts + 15

        await asyncio.gather(
            *(verify_otp(db, EMAIL, "000000", purpose="login") for _ in range(guesses))
        )

        assert db.emailverification.rows[0].attempts == settings.otp_max_attempts

    async def test_a_burst_of_wrong_guesses_locks_out_the_right_code(self):
        db = fake_db(otp_row("123456"))

        await asyncio.gather(
            *(
                verify_otp(db, EMAIL, "000000", purpose="login")
                for _ in range(settings.otp_max_attempts + 15)
            )
        )

        assert await verify_otp(db, EMAIL, "123456", purpose="login") is False


class TestRedeemVerifiedOtp:
    async def test_concurrent_redemptions_spend_the_code_once(self):
        db = fake_db(otp_row("123456", used=True, verifiedAt=datetime.now(timezone.utc)))
        record = await find_verified_otp(db, EMAIL, "login")

        results = await asyncio.gather(
            redeem_verified_otp(db, record, "123456"),
            redeem_verified_otp(db, record, "123456"),
        )

        assert sorted(results) == [False, True]
        assert db.emailverification.rows == []

    async def test_concurrent_wrong_codes_are_all_counted(self):
        db = fake_db(otp_row("123456", used=True, verifiedAt=datetime.now(timezone.utc)))
        record = await find_verified_otp(db, EMAIL, "login")

        await asyncio.gather(
            *(
                redeem_verified_otp(db, record, "000000")
                for _ in range(settings.otp_max_attempts + 15)
            )
        )

        assert db.emailverification.rows[0].attempts == settings.otp_max_attempts


class TestHourlyCap:
    def _spent_codes(self, n: int, *, purpose: str = "login", minutes_ago: int = 10):
        # Spaced out and already used, so only the hourly cap can refuse.
        return [
            otp_row(
                id=f"old-{i}",
                purpose=purpose,
                used=True,
                createdAt=datetime.now(timezone.utc)
                - timedelta(minutes=minutes_ago + i),
            )
            for i in range(n)
        ]

    async def test_the_sixth_code_in_an_hour_is_refused(self):
        db = fake_db(*self._spent_codes(5))

        result = await create_otp(db, EMAIL, purpose="login")

        assert result["created"] is False
        assert 0 < result["resend_after"] <= 3600
        assert len(db.emailverification.rows) == 5

    async def test_the_wait_ends_when_the_oldest_code_leaves_the_window(self):
        db = fake_db(*self._spent_codes(5, minutes_ago=50))

        result = await create_otp(db, EMAIL, purpose="login")

        # The oldest of the five is 54 minutes old, so 6 minutes remain.
        assert 340 <= result["resend_after"] <= 360

    async def test_four_codes_in_an_hour_leave_room_for_a_fifth(self):
        db = fake_db(*self._spent_codes(4))

        result = await create_otp(db, EMAIL, purpose="login")

        assert result["created"] is True

    async def test_codes_older_than_an_hour_do_not_count(self):
        db = fake_db(*self._spent_codes(5, minutes_ago=61))

        result = await create_otp(db, EMAIL, purpose="login")

        assert result["created"] is True

    async def test_the_cap_is_per_purpose(self):
        db = fake_db(*self._spent_codes(5, purpose="password_reset"))

        result = await create_otp(db, EMAIL, purpose="login")

        assert result["created"] is True

    async def test_the_cap_is_per_email(self):
        others = [
            otp_row(
                id=f"other-{i}",
                email="other@test.com",
                used=True,
                createdAt=datetime.now(timezone.utc) - timedelta(minutes=10 + i),
            )
            for i in range(5)
        ]
        db = fake_db(*others)

        result = await create_otp(db, EMAIL, purpose="login")

        assert result["created"] is True
