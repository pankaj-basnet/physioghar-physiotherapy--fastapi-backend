"""A small stateful stand-in for Prisma, enough for the chat service.

It keeps rows in memory, understands the `where` shapes the chat code uses,
enforces the unique keys and the CHECK constraints from
`prisma/migrations/20261125090000_chat`, and rolls a `tx()` block back on error.
That lets the tests check real behaviour (seqs, idempotency, receipts, what is
actually stored) instead of mock call arguments.
"""

from __future__ import annotations

import copy
import itertools
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from prisma.errors import UniqueViolationError


class FakeUniqueViolation(UniqueViolationError):
    def __init__(self, message: str):
        Exception.__init__(self, message)


class CheckViolation(Exception):
    """What Postgres would raise for a failed CHECK constraint."""


_clock = itertools.count()
_ids = itertools.count(1)
_BASE = datetime(2026, 11, 1, tzinfo=timezone.utc)


def tick() -> datetime:
    return _BASE + timedelta(seconds=next(_clock))


def _encrypted(value) -> bool:
    return value is None or str(value).startswith("enc1.")


def _check_conversation(r):
    if (r.type == "DIRECT") != (r.directKey is not None):
        raise CheckViolation("ChatConversation_direct_key_matches_type")
    if not _encrypted(r.title):
        raise CheckViolation("ChatConversation_title_encrypted")


def _check_message(r):
    if not _encrypted(r.body):
        raise CheckViolation("ChatMessage_body_encrypted")
    if r.seq <= 0:
        raise CheckViolation("ChatMessage_seq_positive")
    if r.deletedAt is None:
        ok = (
            (r.type == "TEXT" and r.body is not None)
            or (r.type in ("IMAGE", "FILE") and r.attachmentId is not None)
            or r.type == "SYSTEM"
        )
        if not ok:
            raise CheckViolation("ChatMessage_content_matches_type")


def _check_participant(r):
    if r.lastDeliveredSeq < r.lastReadSeq:
        raise CheckViolation("ChatParticipant_delivered_not_behind_read")


def _check_attachment(r):
    if not str(r.fileName).startswith("enc1."):
        raise CheckViolation("ChatAttachment_file_name_encrypted")


MODELS = {
    "user": {"defaults": {"tokenVersion": 0, "status": "APPROVED"}, "unique": [("email",)]},
    "therapist": {"defaults": {}, "unique": [("userId",)]},
    "session": {"defaults": {"status": "SCHEDULED"}, "unique": []},
    "devicetoken": {"defaults": {}, "unique": [("token",)]},
    "chatconversation": {
        "defaults": {
            "title": None, "directKey": None, "createdById": None, "lastSeq": 0,
            "lastMessageAt": tick, "createdAt": tick,
        },
        "unique": [("directKey",)],
        "check": _check_conversation,
    },
    "chatparticipant": {
        "defaults": {
            "role": "MEMBER", "lastDeliveredSeq": 0, "lastReadSeq": 0,
            "muted": False, "joinedAt": tick,
        },
        "unique": [("conversationId", "userId")],
        "check": _check_participant,
        "no_id": True,
    },
    "chatmessage": {
        "defaults": {
            "type": "TEXT", "body": None, "attachmentId": None, "replyToId": None,
            "createdAt": tick, "editedAt": None, "deletedAt": None,
        },
        "unique": [("conversationId", "seq"), ("senderId", "clientMsgId"), ("attachmentId",)],
        "check": _check_message,
    },
    "chatattachment": {
        "defaults": {"createdAt": tick, "uploadedById": None},
        "unique": [],
        "check": _check_attachment,
    },
}


def _cmp(value, cond) -> bool:
    if not isinstance(cond, dict):
        return value == cond
    for op, arg in cond.items():
        if op == "in" and value not in arg:
            return False
        if op == "not_in" and value in arg:
            return False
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
        if op == "equals" and value != arg:
            return False
    return True


class FakeTable:
    def __init__(self, db: "FakeChatDB", name: str):
        self.db, self.name = db, name
        self.spec = MODELS[name]
        self.rows: list[SimpleNamespace] = []

    # -- matching --------------------------------------------------------

    def _match(self, row, where: dict | None) -> bool:
        for key, cond in (where or {}).items():
            if key == "OR":
                if not any(self._match(row, w) for w in cond):
                    return False
            elif key == "AND":
                if not all(self._match(row, w) for w in cond):
                    return False
            elif key == "participants":
                some = cond["some"]
                if not any(
                    p.conversationId == row.id and self.db.chatparticipant._match(p, some)
                    for p in self.db.chatparticipant.rows
                ):
                    return False
            elif "_" in key and isinstance(cond, dict) and not hasattr(row, key):
                if not self._match(row, cond):  # compound unique, e.g. conversationId_userId
                    return False
            elif not _cmp(getattr(row, key, None), cond):
                return False
        return True

    def _check(self, row, ignore=None):
        for fields in self.spec["unique"]:
            values = tuple(getattr(row, f, None) for f in fields)
            if any(v is None for v in values):
                continue
            for other in self.rows:
                if other is ignore or other is row:
                    continue
                if tuple(getattr(other, f, None) for f in fields) == values:
                    raise FakeUniqueViolation(f"{self.name} {fields} {values}")
        check = self.spec.get("check")
        if check:
            check(row)

    @staticmethod
    def _copy(row):
        return SimpleNamespace(**vars(row)) if row is not None else None

    # -- Prisma API ------------------------------------------------------

    async def create(self, data: dict, **_):
        fields = {}
        for key, default in self.spec["defaults"].items():
            fields[key] = default() if callable(default) else default
        if not self.spec.get("no_id"):
            fields["id"] = f"{self.name}-{next(_ids)}"
        fields.update({k: (v.value if hasattr(v, "value") else v) for k, v in data.items()})
        row = SimpleNamespace(**fields)
        self._check(row)
        self.rows.append(row)
        return self._copy(row)

    def add(self, **fields):
        """Test setup helper: insert without going through checks."""
        row = SimpleNamespace(**fields)
        self.rows.append(row)
        return row

    async def find_unique(self, where: dict, **_):
        return self._copy(next((r for r in self.rows if self._match(r, where)), None))

    async def find_first(self, where: dict | None = None, order=None, **_):
        rows = await self.find_many(where=where, order=order)
        return rows[0] if rows else None

    async def find_many(self, where=None, order=None, skip=0, take=None, **_):
        rows = [r for r in self.rows if self._match(r, where)]
        if order:
            (field, direction), = order.items()
            rows.sort(key=lambda r: getattr(r, field), reverse=direction == "desc")
        rows = rows[skip or 0 :]
        if take is not None:
            rows = rows[:take]
        return [self._copy(r) for r in rows]

    async def count(self, where=None, **_):
        return sum(1 for r in self.rows if self._match(r, where))

    async def update(self, where: dict, data: dict, **_):
        row = next((r for r in self.rows if self._match(r, where)), None)
        if row is None:
            return None
        updated = SimpleNamespace(**{**vars(row), **data})
        self._check(updated, ignore=row)
        vars(row).update(data)
        return self._copy(row)

    async def update_many(self, where: dict, data: dict, **_):
        rows = [r for r in self.rows if self._match(r, where)]
        for row in rows:
            updated = SimpleNamespace(**{**vars(row), **data})
            self._check(updated, ignore=row)
        for row in rows:
            vars(row).update(data)
        return len(rows)

    async def delete_many(self, where=None, **_):
        keep = [r for r in self.rows if not self._match(r, where)]
        removed = len(self.rows) - len(keep)
        self.rows = keep
        return removed


class _Tx:
    def __init__(self, db: "FakeChatDB"):
        self.db = db

    async def __aenter__(self):
        self.snapshot = {name: copy.deepcopy(t.rows) for name, t in self.db.tables.items()}
        return self.db

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is not None:
            for name, rows in self.snapshot.items():
                self.db.tables[name].rows = rows
        return False


_BUMP = re.compile(r'UPDATE "ChatConversation" SET "lastSeq" = "lastSeq" \+ 1')


class FakeChatDB:
    def __init__(self):
        self.tables = {name: FakeTable(self, name) for name in MODELS}
        for name, table in self.tables.items():
            setattr(self, name, table)

    def tx(self):
        return _Tx(self)

    async def query_raw(self, sql: str, *params):
        if _BUMP.search(sql):
            conv = next((r for r in self.chatconversation.rows if r.id == params[0]), None)
            if conv is None:
                return []
            conv.lastSeq += 1
            conv.lastMessageAt = tick()
            return [{"lastSeq": conv.lastSeq}]
        raise NotImplementedError(sql)
