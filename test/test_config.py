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


@pytest.mark.parametrize(
    ("field", "value", "name"),
    [
        ("esewa_env", "production", "ESEWA_ENV"),
        ("esewa_env", "live", "ESEWA_ENV"),
        ("khalti_env", "prod", "KHALTI_ENV"),
        ("khalti_env", "sandbox", "KHALTI_ENV"),
    ],
)
def test_gateway_env_names_must_match_the_rails(field, value, name):
    # A typo used to fall through to the sandbox while real money was charged.
    with pytest.raises(ValidationError, match=name):
        Settings(_env_file=None, secret_key=STRONG_SECRET, **{field: value})


def test_live_mode_refuses_localhost_return_urls():
    with pytest.raises(ValidationError, match="ESEWA_SUCCESS_URL"):
        Settings(_env_file=None, secret_key=STRONG_SECRET, esewa_env="prod")
    with pytest.raises(ValidationError, match="KHALTI_RETURN_URL"):
        Settings(_env_file=None, secret_key=STRONG_SECRET, khalti_env="live")

    live = Settings(
        _env_file=None,
        secret_key=STRONG_SECRET,
        esewa_env="prod",
        esewa_success_url="https://pay.example.com/api/webhooks/payments/esewa",
        esewa_failure_url="https://pay.example.com/api/webhooks/payments/esewa",
        khalti_env="live",
        khalti_return_url="https://pay.example.com/api/webhooks/payments/khalti",
        app_public_url="https://physio.example.com",
    )
    assert live.esewa_env == "prod" and live.khalti_env == "live"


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


SPARROW = {"sms_provider": "sparrow", "sparrow_token": "tok", "sms_sender_id": "PhysioGhar"}
NAN = float("nan")
INF = float("inf")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sms_cost_per_sms_npr", 0),
        ("sms_cost_per_sms_npr", -2),
        ("sms_cost_per_sms_npr", NAN),
        ("sms_cost_per_sms_npr", INF),
        ("sms_monthly_cap_npr", -1),
        ("sms_monthly_cap_npr", NAN),
        ("sms_monthly_cap_npr", INF),
        ("sms_daily_cap_count", -1),
        ("sms_low_credit_threshold", -1),
        ("sms_low_credit_threshold", NAN),
        ("sms_low_credit_threshold", INF),
        ("sms_timeout_seconds", 0),
        ("sms_timeout_seconds", -5),
        ("sms_timeout_seconds", NAN),
        ("sms_timeout_seconds", INF),
    ],
)
def test_sms_numbers_must_be_finite_and_in_range(field, value):
    with pytest.raises(ValidationError, match=field):
        _sms_settings(**{field: value})


@pytest.mark.parametrize("field", ["sms_monthly_cap_npr", "sms_daily_cap_count", "sms_low_credit_threshold"])
def test_a_zero_cap_or_threshold_is_allowed(field):
    assert getattr(_sms_settings(**{field: 0}), field) == 0


@pytest.mark.parametrize(
    "url", ["http://api.sparrowsms.com/v2", "", "   ", "api.sparrowsms.com/v2", "ftp://api.sparrowsms.com/v2"]
)
def test_sparrow_base_url_must_be_https(url):
    with pytest.raises(ValidationError, match="SPARROW_BASE_URL"):
        _sms_settings(**SPARROW, sparrow_base_url=url)


def test_an_https_sparrow_base_url_is_accepted():
    assert _sms_settings(**SPARROW, sparrow_base_url="https://sms.example.com/v2").sms_provider == "sparrow"


def test_the_base_url_is_not_checked_while_sparrow_is_off():
    assert _sms_settings(sparrow_base_url="").sms_provider == "none"


def test_console_provider_allowed_in_development():
    assert _sms_settings(sms_provider="console", uvicorn_reload=True).sms_provider == "console"


def test_console_provider_refused_in_production():
    with pytest.raises(ValidationError, match="SMS_PROVIDER=console"):
        _sms_settings(sms_provider="console", uvicorn_reload=False)


def test_review_windows_default_to_the_contract(monkeypatch):
    monkeypatch.delenv("REVIEW_RATING_WINDOW_DAYS", raising=False)
    monkeypatch.delenv("REVIEW_EDIT_WINDOW_HOURS", raising=False)
    settings = Settings(_env_file=None, secret_key=STRONG_SECRET)
    assert settings.review_rating_window_days == 14
    assert settings.review_edit_window_hours == 48


def test_review_windows_are_configurable(monkeypatch):
    monkeypatch.setenv("REVIEW_RATING_WINDOW_DAYS", "7")
    monkeypatch.setenv("REVIEW_EDIT_WINDOW_HOURS", "24")
    settings = Settings(_env_file=None, secret_key=STRONG_SECRET)
    assert settings.review_rating_window_days == 7
    assert settings.review_edit_window_hours == 24


def test_payout_settings_default_to_the_contract(monkeypatch):
    for key in ("PAYOUT_MIN_NPR", "PAYOUT_MAX_NPR", "PAYOUT_HOLD_DAYS"):
        monkeypatch.delenv(key, raising=False)
    settings = Settings(_env_file=None, secret_key=STRONG_SECRET)
    assert settings.payout_min_npr == 1000
    assert settings.payout_max_npr == 30000
    assert settings.payout_hold_days == 7


def test_payout_settings_are_configurable(monkeypatch):
    monkeypatch.setenv("PAYOUT_MIN_NPR", "500")
    monkeypatch.setenv("PAYOUT_MAX_NPR", "20000")
    monkeypatch.setenv("PAYOUT_HOLD_DAYS", "3")
    settings = Settings(_env_file=None, secret_key=STRONG_SECRET)
    assert (settings.payout_min_npr, settings.payout_max_npr, settings.payout_hold_days) == (500, 20000, 3)
