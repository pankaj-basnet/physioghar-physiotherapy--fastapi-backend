"""In-memory stand-ins for the SMS provider and the SmsMessage table."""

import asyncio
import builtins
from datetime import UTC, datetime
from itertools import count
from types import SimpleNamespace

from prisma.errors import UniqueViolationError

from app.services.sms.base import SendResult, SmsProvider


class FakeSmsProvider(SmsProvider):
    """Records every call; `results` scripts what send() returns, in order."""

    name = "fake"

    def __init__(self, *, enabled: bool = True, credits: float | None = None) -> None:
        self.enabled = enabled
        self.credit_value = credits
        self.results: list[SendResult] = []
        self.sent: list[tuple[str, str]] = []
        self.credit_calls = 0

    async def send(self, to_national: str, text: str) -> SendResult:
        self.sent.append((to_national, text))
        await asyncio.sleep(0)
        return self.results.pop(0) if self.results else SendResult(ok=True, code="200")

    async def credits(self) -> float | None:
        self.credit_calls += 1
        return self.credit_value


class FakeSmsTable:
    """Just enough of `db.smsmessage` for send_sms: unique key, filters, sum."""

    def __init__(self) -> None:
        self.rows: list[SimpleNamespace] = []
        self._ids = count(1)

    def add(self, **fields) -> SimpleNamespace:
        row = SimpleNamespace(
            id=f"sms-{next(self._ids)}",
            userId=None,
            phoneE164="+9779841234567",
            purpose="LOGIN",
            provider="fake",
            status="sent",
            providerCode="200",
            error=None,
            segments=1,
            costNpr=2.0,
            ipHash=None,
            idempotencyKey=f"seed-{len(self.rows)}",
            createdAt=datetime.now(UTC),
        )
        row.__dict__.update(fields)
        self.rows.append(row)
        return row

    @staticmethod
    def _matches(row, where: dict) -> bool:
        for field, cond in where.items():
            if field == "OR":
                if not any(FakeSmsTable._matches(row, branch) for branch in cond):
                    return False
                continue
            value = getattr(row, field)
            if isinstance(cond, dict):
                if "gte" in cond and not value >= cond["gte"]:
                    return False
                if "gt" in cond and not value > cond["gt"]:
                    return False
                if "lt" in cond and not value < cond["lt"]:
                    return False
                if "not" in cond and value == cond["not"]:
                    return False
            elif value != cond:
                return False
        return True

    async def find_unique(self, where: dict):
        await asyncio.sleep(0)
        return next((r for r in self.rows if self._matches(r, where)), None)

    async def find_first(self, where: dict, order: dict | None = None, skip: int = 0):
        await asyncio.sleep(0)
        newest_first = (order or {}).get("createdAt", "desc") == "desc"
        found = sorted(
            (r for r in self.rows if self._matches(r, where)),
            key=lambda r: r.createdAt,
            reverse=newest_first,
        )[skip:]
        return found[0] if found else None

    async def find_many(self, where: dict | None = None, order=None, take: int | None = None):
        await asyncio.sleep(0)
        rows = [r for r in self.rows if self._matches(r, where or {})]
        for clause in reversed(order or []):
            ((field, direction),) = clause.items()
            rows.sort(key=lambda r: getattr(r, field), reverse=direction == "desc")
        return rows[:take] if take is not None else rows

    async def count(self, where: dict) -> int:
        await asyncio.sleep(0)
        return sum(1 for r in self.rows if self._matches(r, where))

    async def group_by(self, by, *, where: dict, sum: dict):
        await asyncio.sleep(0)
        matched = [r for r in self.rows if self._matches(r, where)]
        if not matched:
            return []
        totals = {field: float(builtins.sum(getattr(r, field) for r in matched)) for field in sum}
        return [{by[0]: matched[0].status, "_sum": totals}]

    async def create(self, data: dict):
        await asyncio.sleep(0)
        if any(r.idempotencyKey == data["idempotencyKey"] for r in self.rows):
            raise UniqueViolationError({"error": "Unique constraint failed"})
        return self.add(**{"providerCode": None, "error": None, "costNpr": 0.0, **data})

    async def update(self, where: dict, data: dict):
        await asyncio.sleep(0)
        row = next(r for r in self.rows if r.id == where["id"])
        row.__dict__.update(data)
        return row


def sms_db() -> SimpleNamespace:
    return SimpleNamespace(smsmessage=FakeSmsTable())
