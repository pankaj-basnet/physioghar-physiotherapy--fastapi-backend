"""In-memory stand-in for db.phoneotp, plus the SmsMessage table for IP limits."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from prisma.errors import UniqueViolationError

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
        "claimKey": None,
        "createdAt": now,
    }
    fields.update(over)
    return SimpleNamespace(**fields)


class FakePhoneOtpTable:
    """Every call yields once before it runs, so concurrent callers interleave
    between their awaits; a single call (check plus write) is atomic. `claimKey`
    is unique, as in the database."""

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
        if data.get("claimKey") and any(r.claimKey == data["claimKey"] for r in self.rows):
            raise UniqueViolationError({"error": "Unique constraint failed"})
        while any(r.id == f"otp-{self._next}" for r in self.rows):
            self._next += 1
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

    async def update(self, where: dict, data: dict):
        await asyncio.sleep(0)
        (row,) = self._select(where)
        _apply(row, data)
        return SimpleNamespace(**vars(row))


def phone_user(**over):
    """A verified-phone patient, as the database returns a User row."""
    now = datetime.now(UTC)
    fields = {
        "id": "patient-1",
        "name": "Test Patient",
        "email": "patient@test.com",
        "password": "x",
        "role": "PATIENT",
        "city": "Kathmandu",
        "phone": "9812345678",
        "phoneE164": PHONE,
        "phoneVerifiedAt": now,
        "specialty": None,
        "status": "APPROVED",
        "mustChangePassword": False,
        "hasPassword": True,
        "tokenVersion": 0,
        "createdAt": now,
        "updatedAt": now,
    }
    fields.update(over)
    return SimpleNamespace(**fields)


class FakeUserTable:
    """db.user with the partial unique index on verified phone numbers. Set
    `enforce_unique` to False to model a database where the index is missing."""

    def __init__(self, *rows):
        self.rows = list(rows)
        self.enforce_unique = True

    def _select(self, where: dict) -> list:
        return [r for r in self.rows if _matches(r, where)]

    async def find_unique(self, where: dict):
        await asyncio.sleep(0)
        return next(iter(self._select(where)), None)

    async def find_first(self, where: dict):
        await asyncio.sleep(0)
        return next(iter(self._select(where)), None)

    async def find_many(self, where: dict, take: int | None = None):
        await asyncio.sleep(0)
        return self._select(where)[:take]

    def _check_unique(self, row, data: dict) -> None:
        verified = data.get("phoneVerifiedAt")
        if verified is None or not self.enforce_unique:
            return
        phone = data.get("phoneE164", row.phoneE164)
        if any(o is not row and o.phoneVerifiedAt and o.phoneE164 == phone for o in self.rows):
            raise UniqueViolationError({"error": "Unique constraint failed"})

    async def update(self, where: dict, data: dict):
        await asyncio.sleep(0)
        (row,) = self._select(where)
        self._check_unique(row, data)
        _apply(row, data)
        return row

    async def update_many(self, where: dict, data: dict) -> int:
        await asyncio.sleep(0)
        selected = self._select(where)
        for row in selected:
            self._check_unique(row, data)
            _apply(row, data)
        return len(selected)


def phone_otp_db(*rows, users=()) -> SimpleNamespace:
    return SimpleNamespace(
        phoneotp=FakePhoneOtpTable(*rows),
        smsmessage=FakeSmsTable(),
        user=FakeUserTable(*users),
        devicetoken=SimpleNamespace(delete_many=AsyncMock(return_value=1)),
    )
