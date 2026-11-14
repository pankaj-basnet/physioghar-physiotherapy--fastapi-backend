import asyncio
import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from prisma.errors import UniqueViolationError

from app.config import settings

SALT = "0f0f0f0f0f0f0f0f"


def hash_code(code: str, salt: str = SALT) -> str:
    return hmac.new(
        settings.secret_key.encode(), (salt + code).encode(), hashlib.sha256
    ).hexdigest()


def otp_row(code: str = "123456", *, salt: str | None = SALT, hashed: bool = True, **over):
    """An EmailVerification row as the database returns it."""
    now = datetime.now(timezone.utc)
    fields = {
        "id": "otp-1",
        "email": "patient@test.com",
        "code": hash_code(code, salt) if hashed and salt else code,
        "salt": salt,
        "purpose": "login",
        "used": False,
        "attempts": 0,
        "createdAt": now,
        "expiresAt": now + timedelta(minutes=5),
        "verifiedAt": None,
        "claimKey": None,
    }
    fields.update(over)
    return SimpleNamespace(**fields)


def _matches(row, where: dict) -> bool:
    for field, cond in where.items():
        value = getattr(row, field)
        if not isinstance(cond, dict):
            if value != cond:
                return False
            continue
        for op, arg in cond.items():
            if op == "lt" and not (value is not None and value < arg):
                return False
            if op == "lte" and not (value is not None and value <= arg):
                return False
            if op == "gt" and not (value is not None and value > arg):
                return False
            if op == "gte" and not (value is not None and value >= arg):
                return False
            if op == "not" and value == arg:
                return False
    return True


def _apply(row, data: dict) -> None:
    for field, change in data.items():
        if isinstance(change, dict) and "increment" in change:
            setattr(row, field, getattr(row, field) + change["increment"])
        else:
            setattr(row, field, change)


class FakeOtpTable:
    """In-memory stand-in for db.emailverification.

    Every call yields to the event loop once before it runs, so concurrent
    callers interleave between their awaits the way separate requests do. A
    single call (check plus write) is atomic, like one SQL statement.
    `claimKey` is unique, as in the database.
    """

    def __init__(self, *rows):
        self.rows = list(rows)

    def _select(self, where: dict) -> list:
        return [r for r in self.rows if _matches(r, where)]

    async def find_first(
        self, where: dict, order: dict | None = None, skip: int = 0
    ):
        await asyncio.sleep(0)
        newest_first = (order or {}).get("createdAt", "desc") == "desc"
        found = sorted(
            self._select(where), key=lambda r: r.createdAt, reverse=newest_first
        )[skip:]
        return SimpleNamespace(**vars(found[0])) if found else None

    async def count(self, where: dict) -> int:
        await asyncio.sleep(0)
        return len(self._select(where))

    async def update_many(self, where: dict, data: dict) -> int:
        await asyncio.sleep(0)
        selected = self._select(where)
        for row in selected:
            _apply(row, data)
        return len(selected)

    async def delete_many(self, where: dict) -> int:
        await asyncio.sleep(0)
        selected = self._select(where)
        self.rows = [r for r in self.rows if r not in selected]
        return len(selected)

    async def create(self, data: dict):
        await asyncio.sleep(0)
        if data.get("claimKey") and any(r.claimKey == data["claimKey"] for r in self.rows):
            raise UniqueViolationError({"error": "Unique constraint failed"})
        row = otp_row(**{"id": f"otp-{len(self.rows) + 1}", "hashed": False, **data})
        self.rows.append(row)
        return row


def fake_db(*rows) -> SimpleNamespace:
    return SimpleNamespace(emailverification=FakeOtpTable(*rows))
