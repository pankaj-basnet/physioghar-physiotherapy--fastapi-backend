"""A small stateful stand-in for the Prisma tables the payment code touches.

The MagicMock DB in conftest answers whatever a test pre-sets, which cannot
show a compare-and-set losing a race, a replayed callback being recognised, or
a refund drawing a payment down. This keeps real rows, applies `where`
filters, and enforces the unique constraints that matter for payments.
"""

import itertools
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace


class UniqueViolationError(Exception):
    """Named like prisma.errors.UniqueViolationError; the code matches on name."""


_ids = itertools.count(1)

_DEFAULTS = {
    "payment": lambda: {
        "status": "PENDING", "method": "CASH", "sessionId": None, "currency": "NPR",
        "platformFee": Decimal("0"), "paymentType": None, "transactionRef": None,
        "cardLast4": None, "walletMobile": None, "billingCountry": None,
        "provider": None, "providerTxnId": None, "amountRefunded": Decimal("0"),
        "idempotencyKey": None, "paidAt": None, "chargedAmount": None,
        "chargedCurrency": None, "exchangeRate": None,
    },
    "paymentattempt": lambda: {"status": "INITIATED", "providerRef": None, "failureReason": None},
    "paymentevent": lambda: {
        "processingStatus": "RECEIVED", "attempts": 0, "lastError": None,
        "processedAt": None, "signatureValid": None, "paymentId": None,
        "receivedAt": datetime.now(timezone.utc),
    },
    "refund": lambda: {
        "status": "PENDING", "denyReason": None, "resolvedAt": None, "assigneeId": None,
        "source": "PATIENT_SUBMITTED", "complaintId": None, "notes": None,
        "paymentId": None, "patient": None, "complaint": None,
    },
    "refundtransaction": lambda: {
        "status": "PROCESSING", "providerRefundId": None, "failureReason": None,
        "actorId": None, "currency": "NPR",
    },
    "session": lambda: {
        "status": "SCHEDULED", "therapist": None, "patient": None, "familyMember": None,
        "familyMemberId": None, "type": "HOME_VISIT", "address": "Somewhere",
        "fee": 1500.0, "notes": None, "latitude": None, "longitude": None,
        "landmark": None, "clinicId": None,
    },
}

_UNIQUE = {
    "payment": [("provider", "providerTxnId"), ("userId", "idempotencyKey")],
    "paymentevent": [("provider", "eventId")],
    "paymentattempt": [("requestRef",), ("paymentId", "attemptNo")],
    "refundtransaction": [("paidVia", "providerRefundId")],
}


def _value(v):
    return getattr(v, "value", v)


def _matches(row, where: dict) -> bool:
    for key, cond in (where or {}).items():
        if key == "OR":
            if not any(_matches(row, c) for c in cond):
                return False
            continue
        actual = _value(getattr(row, key, None))
        if isinstance(cond, dict):
            for op, expected in cond.items():
                if op == "in" and actual not in expected:
                    return False
                if op == "notIn" and actual in expected:
                    return False
                if op == "not" and actual == expected:
                    return False
                if op == "lt" and not (actual is not None and actual < expected):
                    return False
                if op == "lte" and not (actual is not None and actual <= expected):
                    return False
                if op == "gt" and not (actual is not None and actual > expected):
                    return False
                if op == "gte" and not (actual is not None and actual >= expected):
                    return False
        elif actual != cond:
            return False
    return True


class FakeTable:
    def __init__(self, name: str):
        self.name = name
        self.rows: dict[str, SimpleNamespace] = {}

    def _check_unique(self, candidate: SimpleNamespace, ignore_id=None):
        for cols in _UNIQUE.get(self.name, []):
            values = tuple(getattr(candidate, c, None) for c in cols)
            if any(v is None for v in values):
                continue
            for row in self.rows.values():
                if row.id != ignore_id and tuple(getattr(row, c, None) for c in cols) == values:
                    raise UniqueViolationError(f"{self.name}{cols}")

    def _apply(self, row, data: dict):
        for key, value in data.items():
            if isinstance(value, dict) and "increment" in value:
                setattr(row, key, (getattr(row, key, 0) or 0) + value["increment"])
            elif hasattr(value, "data") and type(value).__name__ == "Json":
                setattr(row, key, value.data)
            else:
                setattr(row, key, value)
        row.updatedAt = datetime.now(timezone.utc)

    def _find(self, where):
        if "provider_eventId" in where:
            where = where["provider_eventId"]
        return [r for r in self.rows.values() if _matches(r, where)]

    @staticmethod
    def _order(rows, order):
        if not order:
            return rows
        (key, direction), = order.items()
        return sorted(rows, key=lambda r: getattr(r, key), reverse=direction == "desc")

    async def create(self, data, include=None):
        now = datetime.now(timezone.utc)
        fields = {**_DEFAULTS.get(self.name, dict)(), "createdAt": now, "updatedAt": now}
        fields["id"] = data.get("id") or f"{self.name}-{next(_ids)}"
        row = SimpleNamespace(**fields)
        self._apply(row, {k: v for k, v in data.items() if k != "id"})
        self._check_unique(row)
        self.rows[row.id] = row
        return row

    async def find_unique(self, where, include=None):
        found = self._find(where)
        return found[0] if found else None

    async def find_first(self, where=None, order=None, include=None):
        found = self._order(self._find(where or {}), order)
        return found[0] if found else None

    async def find_many(self, where=None, order=None, take=None, skip=None, include=None):
        found = self._order(self._find(where or {}), order)
        return found[: take] if take else found

    async def count(self, where=None):
        return len(self._find(where or {}))

    async def update(self, where, data, include=None):
        row = self.rows.get(where["id"])
        if row is None:
            raise LookupError(f"{self.name} {where['id']} not found")
        probe = SimpleNamespace(**vars(row))
        self._apply(probe, data)
        self._check_unique(probe, ignore_id=row.id)
        self._apply(row, data)
        return row

    async def update_many(self, where, data):
        found = self._find(where)
        for row in found:
            probe = SimpleNamespace(**vars(row))
            self._apply(probe, data)
            self._check_unique(probe, ignore_id=row.id)
            self._apply(row, data)
        return len(found)

    async def delete(self, where):
        return self.rows.pop(where["id"], None)


class _FakeTransaction:
    """`async with db.tx() as tx`, which here is the database itself."""

    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, *_exc):
        return False


class FakeDB:
    TABLES = (
        "payment", "paymentattempt", "paymentevent", "paymentauditlog", "refund",
        "refundtransaction", "session", "adminnotification", "pointtransaction",
        "notification", "activitylog", "setting", "therapist", "user",
        "patientprofile",
    )

    def __init__(self):
        for name in self.TABLES:
            setattr(self, name, FakeTable(name))

    def tx(self):
        return _FakeTransaction(self)

    def statuses(self, payment_id: str) -> list[tuple[str, str, str]]:
        """The audit trail of a payment as (from, to, source)."""
        rows = sorted(
            (r for r in self.paymentauditlog.rows.values() if r.paymentId == payment_id),
            key=lambda r: r.createdAt,
        )
        return [(r.fromStatus, r.toStatus, r.source) for r in rows]
