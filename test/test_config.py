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
