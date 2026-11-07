from app.services.otp import create_otp, verify_otp

from .otp_fakes import hash_code, otp_row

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
