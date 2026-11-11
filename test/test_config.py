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
