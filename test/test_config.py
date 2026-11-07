"""Regression tests for ``Settings`` env parsing.

The API and docker-compose share a single ``.env``. pydantic-settings defaults
to ``extra="forbid"``, so a compose-only key in that file (``POSTGRES_PASSWORD``)
previously crashed startup with a ``ValidationError``. These tests lock in that
the shared key is accepted while the SECRET_KEY hardening still rejects
placeholders and weak values.
"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings

STRONG_SECRET = "unit-test-secret-0123456789abcdef0123456789abcdef"


def test_shared_env_with_postgres_password_starts(tmp_path: Path, monkeypatch):
    """A compose-style .env containing POSTGRES_PASSWORD must load cleanly."""
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"SECRET_KEY={STRONG_SECRET}\nPOSTGRES_PASSWORD=postgres\n",
        encoding="utf-8",
    )

    settings = Settings(_env_file=env_file)

    assert settings.secret_key == STRONG_SECRET
    assert settings.postgres_password == "postgres"


def test_postgres_password_optional(monkeypatch):
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    settings = Settings(_env_file=None, secret_key=STRONG_SECRET)
    assert settings.postgres_password == ""


def test_postgres_password_from_environment(monkeypatch):
    monkeypatch.setenv("POSTGRES_PASSWORD", "envpass")
    settings = Settings(_env_file=None, secret_key=STRONG_SECRET)
    assert settings.postgres_password == "envpass"


@pytest.mark.parametrize(
    "bad_secret",
    ["", "short", "your-secret-key-here", "super-secret-key-change-in-production"],
)
def test_weak_secret_key_rejected(bad_secret: str):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, secret_key=bad_secret)


def test_disallowed_algorithm_rejected():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, secret_key=STRONG_SECRET, algorithm="none")


def _sms_settings(**overrides):
    return Settings(_env_file=None, secret_key=STRONG_SECRET, **overrides)


def test_sms_defaults_are_disabled_with_contract_values(monkeypatch):
    for key in ("SMS_PROVIDER", "SPARROW_TOKEN", "SMS_SENDER_ID"):
        monkeypatch.delenv(key, raising=False)
    settings = _sms_settings()
    assert settings.sms_provider == "none"
    assert settings.sparrow_token == ""
    assert settings.sparrow_base_url == "https://api.sparrowsms.com/v2"
    assert settings.sms_sender_id == ""
    assert settings.sms_timeout_seconds == 10
    assert settings.sms_cost_per_sms_npr == 2.0
    assert settings.sms_monthly_cap_npr == 5000
    assert settings.sms_daily_cap_count == 500
    assert settings.sms_low_credit_threshold == 50


def test_sms_provider_blank_means_none():
    assert _sms_settings(sms_provider="  ").sms_provider == "none"


def test_sms_provider_is_case_insensitive():
    assert _sms_settings(sms_provider="Console").sms_provider == "console"


def test_sms_provider_unknown_rejected():
    with pytest.raises(ValidationError):
        _sms_settings(sms_provider="twilio")


@pytest.mark.parametrize(
    "missing",
    [
        {"sparrow_token": "", "sms_sender_id": "PhysioGhar"},
        {"sparrow_token": "tok", "sms_sender_id": ""},
        {"sparrow_token": " ", "sms_sender_id": " "},
    ],
)
def test_sparrow_requires_token_and_sender_id(missing):
    with pytest.raises(ValidationError, match="SPARROW_TOKEN and SMS_SENDER_ID"):
        _sms_settings(sms_provider="sparrow", **missing)


def test_sparrow_with_token_and_sender_id_starts():
    settings = _sms_settings(
        sms_provider="sparrow", sparrow_token="tok", sms_sender_id="PhysioGhar"
    )
    assert settings.sms_provider == "sparrow"


def test_console_provider_allowed_in_development():
    assert _sms_settings(sms_provider="console", uvicorn_reload=True).sms_provider == "console"


def test_console_provider_refused_in_production():
    with pytest.raises(ValidationError, match="SMS_PROVIDER=console"):
        _sms_settings(sms_provider="console", uvicorn_reload=False)
