"""The dev email provider logs the OTP code found in the rendered email."""

import asyncio
import logging

from app.services.email.log import LogEmailProvider
from app.services.otp import _render_otp_email


def test_log_provider_finds_the_code_in_the_real_otp_template(caplog):
    html = _render_otp_email("Asha", "483920", "login")

    with caplog.at_level(logging.WARNING):
        asyncio.run(LogEmailProvider().send("asha@test.com", "Your code", html))

    assert "OTP 483920" in caplog.text
