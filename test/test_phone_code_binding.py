"""A login or reset code works for the account it was issued to, not for whoever
holds the number later."""

from .phone_otp_fakes import phone_otp_row, phone_user
from .test_phone_auth import make  # noqa: F401  (fixture)


def test_a_code_issued_to_one_account_does_not_sign_in_the_next_holder_of_the_number(make):  # noqa: F811
    # The code was issued while patient-1 held the verified number; patient-2
    # (a different account) has since verified it.
    new_holder = phone_user(id="patient-2", email="new@test.com")
    h = make(new_holder)
    h.db.phoneotp.rows.append(phone_otp_row("123456", userId="patient-1", purpose="login"))

    response = h.post("/login", json={"phone": "9812345678", "code": "123456"})

    assert response.status_code == 400


def test_a_login_code_cannot_reset_and_a_phone_verify_code_cannot_sign_in(make):  # noqa: F811
    h = make(phone_user())
    h.db.phoneotp.rows.append(phone_otp_row("123456", purpose="login", id="a"))
    h.db.phoneotp.rows.append(phone_otp_row("654321", purpose="phone_verify", id="b"))

    reset = h.post("/reset-password", json={"phone": "9812345678", "code": "123456", "newPassword": "NewPass#123"})
    login = h.post("/login", json={"phone": "9812345678", "code": "654321"})

    assert reset.status_code == 400 and login.status_code == 400


def test_a_reset_code_issued_to_one_account_does_not_reset_the_next_holder(make):  # noqa: F811
    h = make(phone_user(id="patient-2", email="new@test.com"))
    h.db.phoneotp.rows.append(phone_otp_row("123456", userId="patient-1", purpose="password_reset"))

    response = h.post(
        "/reset-password", json={"phone": "9812345678", "code": "123456", "newPassword": "NewPass#123"}
    )

    assert response.status_code == 400


def test_a_code_still_works_for_the_account_it_was_issued_to(make):  # noqa: F811
    h = make(phone_user())
    h.db.phoneotp.rows.append(phone_otp_row("123456", userId="patient-1", purpose="login"))

    assert h.post("/login", json={"phone": "9812345678", "code": "123456"}).status_code == 200
