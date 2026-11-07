import pytest

from app.services.phone import (
    Normalized,
    mask_phone,
    national_from_e164,
    normalize_nepal_mobile,
)


@pytest.mark.parametrize(
    "raw",
    [
        "9841234567",
        " 9841234567 ",
        "984-123-4567",
        "984 123 4567",
        "(984) 123-4567",
        "09841234567",
        "+9779841234567",
        "+977 984 123 4567",
        "+977 98-4123 4567",
        "9779841234567",
        "009779841234567",
        "00977 9841234567",
    ],
)
def test_normalizes_98_mobile_formats(raw):
    assert normalize_nepal_mobile(raw) == Normalized("9841234567", "+9779841234567")


@pytest.mark.parametrize(
    "raw,national",
    [("9612345678", "9612345678"), ("9712345678", "9712345678"), ("9801234567", "9801234567")],
)
def test_accepts_96_97_98_prefixes(raw, national):
    result = normalize_nepal_mobile(raw)
    assert result is not None
    assert result.national == national
    assert result.e164 == "+977" + national


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        None,
        "01-4123456",
        "014123456",
        "+977 1 4123456",
        "984123456",
        "98412345678",
        "+97798412345678",
        "abcdefghij",
        "98412345ab",
        "98x1234567",
        "9541234567",
        "9941234567",
        "+919841234567",
        "+14155552671",
        "+9779841234567 ext 5",
        "984+1234567",
        "98412345671234",
    ],
)
def test_rejects_non_nepali_mobiles(raw):
    assert normalize_nepal_mobile(raw) is None


@pytest.mark.parametrize(
    "value,masked",
    [
        ("+9779841234567", "98****4567"),
        ("9841234567", "98****4567"),
        ("9779841234567", "98****4567"),
    ],
)
def test_mask_phone(value, masked):
    assert mask_phone(value) == masked


def test_mask_phone_hides_everything_for_unparseable_input():
    assert mask_phone("12") == "****"
    assert mask_phone("") == "****"


def test_national_from_e164():
    assert national_from_e164("+9779841234567") == "9841234567"
