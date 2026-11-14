"""Two accounts that both hold a number as verified (the partial unique index is
gone, as after `prisma db push`) must never be told apart by an arbitrary pick."""

import logging

import pytest

from .phone_otp_fakes import PHONE, phone_otp_row, phone_user
from .test_phone_auth import make  # noqa: F401  (fixture)

LOGGER = "app.services.phone_otp"
SHARED = {"phone": "9812345678"}


def two_holders():
    return phone_user(), phone_user(id="patient-2", email="other@test.com")


def test_verifying_a_number_another_account_already_verified_is_a_conflict(make):  # noqa: F811
    user = phone_user(phoneVerifiedAt=None)
    owner = phone_user(id="patient-2", email="other@test.com")
    h = make(user, owner)
    h.db.user.enforce_unique = False
    h.act_as(user)
    h.db.phoneotp.rows.append(phone_otp_row("123456", purpose="phone_verify", userId=user.id))

    response = h.post("/verify-otp", json={"code": "123456"})

    assert response.status_code == 409
    assert response.json()["message"] == "This phone number is already verified on another account"
    assert user.phoneVerifiedAt is None


def test_verifying_a_number_nobody_else_verified_still_works(make):  # noqa: F811
    user = phone_user(phoneVerifiedAt=None)
    other = phone_user(id="patient-2", email="other@test.com", phoneVerifiedAt=None)
    h = make(user, other)
    h.act_as(user)
    h.db.phoneotp.rows.append(phone_otp_row("123456", purpose="phone_verify", userId=user.id))

    response = h.post("/verify-otp", json={"code": "123456"})

    assert response.status_code == 200
    assert user.phoneVerifiedAt is not None


@pytest.mark.parametrize("path", ["/login/send-otp", "/forgot-password"])
def test_sending_a_code_for_an_ambiguous_number_is_a_silent_no_op(make, path, caplog):  # noqa: F811
    h = make(*two_holders())

    with caplog.at_level(logging.ERROR, logger=LOGGER):
        response = h.post(path, json=SHARED)

    assert response.status_code == 202
    assert h.provider.sent == []
    h.email.assert_not_awaited()
    assert h.db.phoneotp.rows == []
    (record,) = [r for r in caplog.records if r.name == LOGGER]
    assert record.levelno == logging.ERROR
    assert "98****5678" in record.getMessage()
    assert PHONE not in caplog.text and SHARED["phone"] not in caplog.text


@pytest.mark.parametrize(
    ("path", "purpose", "extra"),
    [("/login", "login", {}), ("/reset-password", "password_reset", {"newPassword": "NewPass#123"})],
)
def test_a_code_for_an_ambiguous_number_is_refused(make, path, purpose, extra):  # noqa: F811
    first, second = two_holders()
    h = make(first, second)
    for holder in (first, second):
        h.db.phoneotp.rows.append(phone_otp_row("123456", purpose=purpose, userId=holder.id, id=holder.id))

    response = h.post(path, json={**SHARED, "code": "123456", **extra})

    assert response.status_code == 400
    assert all(row.usedAt is None for row in h.db.phoneotp.rows)


def test_an_unambiguous_number_still_signs_in(make):  # noqa: F811
    h = make(phone_user(), phone_user(id="patient-2", email="other@test.com", phoneVerifiedAt=None))
    h.db.phoneotp.rows.append(phone_otp_row("123456", purpose="login", userId="patient-1"))

    assert h.post("/login", json={**SHARED, "code": "123456"}).status_code == 200
