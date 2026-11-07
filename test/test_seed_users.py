"""scripts/seed-users.py goes through phone_columns like every other phone writer,
so seeded accounts get a phoneE164 and can use the phone flows."""

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "seed-users.py"


class FakeDb:
    def __init__(self):
        self.created = []
        self.user = SimpleNamespace(find_unique=self._none, create=self._create, update=self._none)

    async def _none(self, **_):
        return None

    async def _create(self, data):
        self.created.append(data)
        return SimpleNamespace(id=f"u{len(self.created)}", role=data["role"])

    async def connect(self):
        pass

    async def disconnect(self):
        pass


@pytest.fixture
def seeded(monkeypatch):
    spec = importlib.util.spec_from_file_location("seed_users_script", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db = FakeDb()
    monkeypatch.setattr(module, "Prisma", lambda **_: db)
    monkeypatch.setattr(module.bcrypt, "hashpw", lambda *_: b"hashed")
    asyncio.run(module.main())
    return module, db


def test_every_seeded_user_gets_the_normalised_phone_columns(seeded):
    module, db = seeded

    assert len(db.created) == len(module.USERS) > 0
    for data in db.created:
        assert len(data["phone"]) == 10
        assert data["phoneE164"] == "+977" + data["phone"]
