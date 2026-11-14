from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services.phone import (
    INVALID_PHONE_MESSAGE,
    InvalidPhoneError,
    phone_columns,
    set_user_phone,
    validate_phone_input,
)

VERIFIED_AT = datetime(2026, 11, 1, 9, 0)


def _user(
    phone: str | None = "9841234567",
    e164: str | None = "+9779841234567",
    verified_at: datetime | None = VERIFIED_AT,
):
    return SimpleNamespace(id="u1", phone=phone, phoneE164=e164, phoneVerifiedAt=verified_at)


class TestPhoneColumns:
    def test_valid_number_gives_national_and_e164(self):
        assert phone_columns("+977 98-4123 4567") == {
            "phone": "9841234567",
            "phoneE164": "+9779841234567",
        }

    @pytest.mark.parametrize("raw", [None, "", "   "])
    def test_empty_clears_when_allowed(self, raw):
        assert phone_columns(raw, allow_clear=True) == {"phone": None, "phoneE164": None}

    @pytest.mark.parametrize("raw", [None, "", "   "])
    def test_empty_is_invalid_when_not_allowed(self, raw):
        with pytest.raises(InvalidPhoneError):
            phone_columns(raw)

    @pytest.mark.parametrize("raw", ["01-4123456", "98412345", "abc", "+919841234567"])
    def test_invalid_raises_422_with_message(self, raw):
        with pytest.raises(InvalidPhoneError) as exc:
            phone_columns(raw, allow_clear=True)
        assert exc.value.status_code == 422
        assert exc.value.detail == INVALID_PHONE_MESSAGE


class TestValidatePhoneInput:
    def test_returns_national_form(self):
        assert validate_phone_input("+977 984 123 4567") == "9841234567"

    @pytest.mark.parametrize("raw", [None, "", "  "])
    def test_empty_passes_through(self, raw):
        assert validate_phone_input(raw) == raw

    def test_invalid_raises(self):
        with pytest.raises(InvalidPhoneError):
            validate_phone_input("12345")


class TestSetUserPhone:
    async def test_changed_number_clears_verification_and_mirrors_profile(self, mock_db):
        mock_db.user.find_unique.return_value = _user()
        mock_db.user.update.return_value = _user("9851234567", "+9779851234567", None)

        user = await set_user_phone(mock_db, "u1", "985-123-4567")

        mock_db.user.update.assert_awaited_once_with(
            where={"id": "u1"},
            data={"phone": "9851234567", "phoneE164": "+9779851234567", "phoneVerifiedAt": None},
        )
        mock_db.patientprofile.update_many.assert_awaited_once_with(
            where={"userId": "u1"}, data={"phone": "9851234567"}
        )
        assert user.phoneVerifiedAt is None

    async def test_same_number_keeps_verification(self, mock_db):
        mock_db.user.find_unique.return_value = _user()

        user = await set_user_phone(mock_db, "u1", "+977 9841234567")

        mock_db.user.update.assert_not_awaited()
        assert user.phoneVerifiedAt == VERIFIED_AT

    async def test_same_number_in_legacy_display_form_is_rewritten_and_stays_verified(self, mock_db):
        mock_db.user.find_unique.return_value = _user(phone="+977 984-123-4567")
        mock_db.user.update.return_value = _user()

        await set_user_phone(mock_db, "u1", "9841234567")

        mock_db.user.update.assert_awaited_once_with(
            where={"id": "u1"}, data={"phone": "9841234567", "phoneE164": "+9779841234567"}
        )

    async def test_same_number_still_mirrors_profile(self, mock_db):
        mock_db.user.find_unique.return_value = _user()

        await set_user_phone(mock_db, "u1", "9841234567")

        mock_db.patientprofile.update_many.assert_awaited_once_with(
            where={"userId": "u1"}, data={"phone": "9841234567"}
        )

    async def test_first_number_on_an_account_without_one(self, mock_db):
        mock_db.user.find_unique.return_value = _user(None, None, None)
        mock_db.user.update.return_value = _user()

        await set_user_phone(mock_db, "u1", "9841234567")

        mock_db.user.update.assert_awaited_once_with(
            where={"id": "u1"},
            data={"phone": "9841234567", "phoneE164": "+9779841234567", "phoneVerifiedAt": None},
        )

    async def test_clear_empties_user_and_profile(self, mock_db):
        mock_db.user.find_unique.return_value = _user()
        mock_db.user.update.return_value = _user(None, None, None)

        await set_user_phone(mock_db, "u1", "", allow_clear=True)

        mock_db.user.update.assert_awaited_once_with(
            where={"id": "u1"},
            data={"phone": None, "phoneE164": None, "phoneVerifiedAt": None},
        )
        mock_db.patientprofile.update_many.assert_awaited_once_with(
            where={"userId": "u1"}, data={"phone": ""}
        )

    async def test_invalid_number_writes_nothing(self, mock_db):
        with pytest.raises(InvalidPhoneError):
            await set_user_phone(mock_db, "u1", "01-4123456")

        mock_db.user.find_unique.assert_not_awaited()
        mock_db.user.update.assert_not_awaited()
        mock_db.patientprofile.update_many.assert_not_awaited()

    async def test_empty_without_allow_clear_is_invalid(self, mock_db):
        with pytest.raises(InvalidPhoneError):
            await set_user_phone(mock_db, "u1", None)

        mock_db.user.update.assert_not_awaited()
