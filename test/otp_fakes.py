import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.config import settings

SALT = "0f0f0f0f0f0f0f0f"


def hash_code(code: str, salt: str = SALT) -> str:
    return hmac.new(
        settings.secret_key.encode(), (salt + code).encode(), hashlib.sha256
    ).hexdigest()


def otp_row(code: str = "123456", *, salt: str | None = SALT, hashed: bool = True, **over):
    """An EmailVerification row as the database returns it."""
    now = datetime.now(timezone.utc)
    fields = dict(
        id="otp-1",
        email="patient@test.com",
        code=hash_code(code, salt) if hashed and salt else code,
        salt=salt,
        purpose="login",
        used=False,
        attempts=0,
        createdAt=now,
        expiresAt=now + timedelta(minutes=5),
        verifiedAt=None,
    )
    fields.update(over)
    return SimpleNamespace(**fields)
