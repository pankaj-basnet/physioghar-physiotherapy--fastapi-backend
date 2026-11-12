"""The payout sequence and partial index exist however the database was built.

`prisma db push` (both compose files) runs no migration SQL, so the API makes
sure of them itself at startup.
"""

import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.payout_schema import PAYOUT_SCHEMA_SQL, ensure_payout_objects

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = ROOT / "prisma/migrations/20261110010000_payout_accounts_requests/migration.sql"
DOCS = ROOT / "docs/earnings_payouts.md"


def squash(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip().rstrip(";")


def without_guard(sql: str) -> str:
    return squash(sql).replace(" IF NOT EXISTS", "")


class TestEnsure:
    async def test_issues_both_statements(self):
        db = MagicMock(execute_raw=AsyncMock())

        await ensure_payout_objects(db)

        issued = [call.args[0] for call in db.execute_raw.await_args_list]
        assert issued == list(PAYOUT_SCHEMA_SQL)
        assert len(issued) == 2
        assert "payout_reference_seq" in issued[0]
        assert "PayoutAccount_active_number_key" in issued[1]

    async def test_every_statement_is_safe_to_repeat(self):
        assert all("IF NOT EXISTS" in sql for sql in PAYOUT_SCHEMA_SQL)

    async def test_a_failure_is_logged_and_stops_startup(self, caplog):
        db = MagicMock(execute_raw=AsyncMock(side_effect=RuntimeError("boom")))

        with caplog.at_level("ERROR"), pytest.raises(RuntimeError, match="boom"):
            await ensure_payout_objects(db)

        assert "payout" in caplog.text.lower()
        assert db.execute_raw.await_count == 1


class TestOneSourceOfTruth:
    def test_matches_the_migration(self):
        migration = squash(MIGRATION.read_text(encoding="utf-8"))
        for sql in PAYOUT_SCHEMA_SQL:
            assert without_guard(sql) in migration

    def test_the_docs_show_the_same_sql(self):
        docs = squash(DOCS.read_text(encoding="utf-8"))
        for sql in PAYOUT_SCHEMA_SQL:
            assert squash(sql) in docs


class TestStartup:
    async def test_a_missing_sequence_fails_startup_loudly(self, monkeypatch):
        from app import main

        fake_db = MagicMock()
        fake_db.connect = AsyncMock()
        fake_db.disconnect = AsyncMock()
        fake_db.execute_raw = AsyncMock(side_effect=RuntimeError("no permission"))
        monkeypatch.setattr(main, "db", fake_db)
        monkeypatch.setattr(main, "setup_logging", lambda *_: None)
        started = MagicMock()
        monkeypatch.setattr(main, "start_reminder_scheduler", started)

        with pytest.raises(RuntimeError, match="no permission"):
            async with main.lifespan(main.app):
                pytest.fail("the app must not serve without the payout sequence")

        started.assert_not_called()

    async def test_the_ensure_step_runs_after_connect(self, monkeypatch):
        from app import main

        events = []
        fake_db = MagicMock()
        fake_db.connect = AsyncMock(side_effect=lambda: events.append("connect"))
        fake_db.disconnect = AsyncMock()
        fake_db.execute_raw = AsyncMock(side_effect=lambda *_: events.append("ensure"))
        monkeypatch.setattr(main, "db", fake_db)
        monkeypatch.setattr(main.settings, "rate_limit_enabled", False)
        monkeypatch.setattr(main, "setup_logging", lambda *_: None)
        monkeypatch.setattr(main, "start_reminder_scheduler", lambda: events.append("start"))
        monkeypatch.setattr(main, "stop_reminder_scheduler", AsyncMock())
        monkeypatch.setattr(main, "drain_pending", AsyncMock())

        async with main.lifespan(main.app):
            pass

        assert events == ["connect", "ensure", "ensure", "start"]
