"""scripts/seed-users.py gives seeded accounts a phoneE164 so they can use the phone
flows, and stays free of imports from the app package (they register a second
Prisma client and the script, which docker-entrypoint.sh runs on every start,
crashes)."""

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


def test_the_script_does_not_import_the_app_package():
    source = SCRIPT.read_text(encoding="utf-8")

    assert "from app" not in source
    assert "import app" not in source
