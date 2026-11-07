"""In-memory stand-in for db.phoneotp, plus the SmsMessage table for IP limits."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.config import settings
from app.services.otp import hash_code

from .otp_fakes import _apply, _matches
from .sms_fakes import FakeSmsTable

PHONE = "+9779812345678"
SALT = "0f0f0f0f0f0f0f0f"


def phone_otp_row(code: str = "123456", **over):
    """A PhoneOtp row as the database returns it."""
    now = datetime.now(UTC)
    fields = {
        "id": "otp-1",
        "phoneE164": PHONE,
        "userId": "patient-1",
        "purpose": "login",
        "codeHash": hash_code(SALT, code),
        "salt": SALT,
        "expiresAt": now + timedelta(minutes=settings.otp_expire_minutes),
        "usedAt": None,
        "attempts": 0,
        "createdAt": now,
    }
    fields.update(over)
    return SimpleNamespace(**fields)


class FakePhoneOtpTable:
    """Every call yields once before it runs, so concurrent callers interleave
    between their awaits; a single call (check plus write) is atomic."""

    def __init__(self, *rows):
        self.rows = list(rows)
        self._next = len(self.rows) + 1

    def _select(self, where: dict) -> list:
        return [r for r in self.rows if _matches(r, where)]

    async def find_first(self, where: dict, order: dict | None = None, skip: int = 0):
        await asyncio.sleep(0)
        newest_first = (order or {}).get("createdAt", "desc") == "desc"
        found = sorted(self._select(where), key=lambda r: r.createdAt, reverse=newest_first)[skip:]
        return SimpleNamespace(**vars(found[0])) if found else None

    async def count(self, where: dict) -> int:
        await asyncio.sleep(0)
        return len(self._select(where))

    async def create(self, data: dict):
        await asyncio.sleep(0)
        row = phone_otp_row(id=f"otp-{self._next}", **data)
        self._next += 1
        self.rows.append(row)
        return SimpleNamespace(**vars(row))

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

    async def delete(self, where: dict):
        await asyncio.sleep(0)
        self.rows = [r for r in self.rows if r.id != where["id"]]


def phone_otp_db(*rows) -> SimpleNamespace:
    return SimpleNamespace(phoneotp=FakePhoneOtpTable(*rows), smsmessage=FakeSmsTable())
