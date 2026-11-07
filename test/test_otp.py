import asyncio
from datetime import datetime, timezone

from app.config import settings
from app.services.otp import create_otp, find_verified_otp, redeem_verified_otp, verify_otp

from .otp_fakes import fake_db, hash_code, otp_row

EMAIL = "patient@test.com"
NOW_UTC = datetime.now(timezone.utc)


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
        db = fake_db(otp_row("123456", used=True, verifiedAt=NOW_UTC))
        record = await find_verified_otp(db, EMAIL, "login")

        results = await asyncio.gather(
            redeem_verified_otp(db, record, "123456"),
            redeem_verified_otp(db, record, "123456"),
        )

        assert sorted(results) == [False, True]
        assert db.emailverification.rows == []

    async def test_concurrent_wrong_codes_are_all_counted(self):
        db = fake_db(otp_row("123456", used=True, verifiedAt=NOW_UTC))
        record = await find_verified_otp(db, EMAIL, "login")

        await asyncio.gather(
            *(
                redeem_verified_otp(db, record, "000000")
                for _ in range(settings.otp_max_attempts + 15)
            )
        )

        assert db.emailverification.rows[0].attempts == settings.otp_max_attempts
