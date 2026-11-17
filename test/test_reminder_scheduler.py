"""The scheduler loop: survives failures, stops on cancel, honours the switch."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.config import Settings
from app.services import reminder_scheduler
from app.services.reminder_scheduler import (
    INTERVAL_SECONDS,
    reminder_loop,
    start_reminder_scheduler,
    stop_reminder_scheduler,
)

STRONG_SECRET = "unit-test-secret-0123456789abcdef0123456789abcdef"


@pytest.fixture(autouse=True)
def _no_leftover_task(monkeypatch):
    monkeypatch.setattr(reminder_scheduler, "_task", None)


@pytest.fixture(autouse=True)
def expiry(monkeypatch):
    run = AsyncMock(return_value=0)
    monkeypatch.setattr(reminder_scheduler, "expire_overdue_packages", run)
    return run


def _sleeps_then_cancels(times):
    """A fake `asyncio.sleep` that lets `times` pauses pass, then cancels the loop."""
    slept = []

    async def sleep(seconds):
        slept.append(seconds)
        if len(slept) >= times:
            raise asyncio.CancelledError

    return sleep, slept


class TestLoop:
    async def test_each_tick_also_expires_overdue_packages(self, monkeypatch, expiry):
        monkeypatch.setattr(reminder_scheduler, "run_reminder_pass", AsyncMock(return_value=0))
        sleep, _ = _sleeps_then_cancels(2)
        db = MagicMock()

        with pytest.raises(asyncio.CancelledError):
            await reminder_loop(db, sleep=sleep)

        assert expiry.await_count == 2
        expiry.assert_awaited_with(db)

    async def test_a_failed_reminder_pass_does_not_skip_expiry(self, monkeypatch, expiry):
        monkeypatch.setattr(
            reminder_scheduler, "run_reminder_pass", AsyncMock(side_effect=RuntimeError)
        )
        sleep, _ = _sleeps_then_cancels(1)

        with pytest.raises(asyncio.CancelledError):
            await reminder_loop(MagicMock(), sleep=sleep)

        expiry.assert_awaited_once()

    async def test_it_runs_a_pass_then_sleeps_a_minute_and_repeats(self, monkeypatch):
        run = AsyncMock(side_effect=[1, 0, 2])
        monkeypatch.setattr(reminder_scheduler, "run_reminder_pass", run)
        sleep, slept = _sleeps_then_cancels(3)

        with pytest.raises(asyncio.CancelledError):
            await reminder_loop(MagicMock(), sleep)

        assert run.await_count == 3
        assert slept == [INTERVAL_SECONDS] * 3
        assert INTERVAL_SECONDS == 60

    async def test_a_raising_pass_is_logged_and_the_loop_carries_on(
        self, monkeypatch, caplog
    ):
        run = AsyncMock(side_effect=[RuntimeError("db down"), 1, RuntimeError("again")])
        monkeypatch.setattr(reminder_scheduler, "run_reminder_pass", run)
        sleep, slept = _sleeps_then_cancels(3)

        with pytest.raises(asyncio.CancelledError):
            await reminder_loop(MagicMock(), sleep)

        assert run.await_count == 3
        assert len(slept) == 3
        assert "reminder pass failed" in caplog.text

    async def test_the_loop_passes_the_database_to_the_pass(self, monkeypatch):
        run = AsyncMock(return_value=0)
        monkeypatch.setattr(reminder_scheduler, "run_reminder_pass", run)
        database = MagicMock()
        sleep, _ = _sleeps_then_cancels(1)

        with pytest.raises(asyncio.CancelledError):
            await reminder_loop(database, sleep)

        run.assert_awaited_once_with(database)

    async def test_cancelling_a_sleeping_loop_ends_the_task(self, monkeypatch):
        monkeypatch.setattr(
            reminder_scheduler, "run_reminder_pass", AsyncMock(return_value=0)
        )
        sleeping = asyncio.Event()
        never = asyncio.Event()

        async def sleep(_seconds):
            sleeping.set()
            await never.wait()

        task = asyncio.create_task(reminder_loop(MagicMock(), sleep))
        await sleeping.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert task.cancelled()


class TestStartStop:
    @pytest.fixture
    def blocking_loop(self, monkeypatch):
        started = []

        async def fake_loop(database):
            started.append(database)
            await asyncio.Event().wait()

        monkeypatch.setattr(reminder_scheduler, "reminder_loop", fake_loop)
        return started

    async def test_start_launches_one_task_on_the_app_database(
        self, monkeypatch, blocking_loop
    ):
        monkeypatch.setattr(reminder_scheduler.settings, "reminders_enabled", True)

        start_reminder_scheduler()
        start_reminder_scheduler()
        await asyncio.sleep(0)

        assert blocking_loop == [reminder_scheduler.db]
        await stop_reminder_scheduler()

    async def test_stop_cancels_the_task_and_clears_it(self, monkeypatch, blocking_loop):
        monkeypatch.setattr(reminder_scheduler.settings, "reminders_enabled", True)
        start_reminder_scheduler()
        task = reminder_scheduler._task
        await asyncio.sleep(0)

        await stop_reminder_scheduler()

        assert task.cancelled()
        assert reminder_scheduler._task is None

    async def test_stop_without_start_is_a_no_op(self):
        await stop_reminder_scheduler()

    async def test_it_can_be_started_again_after_a_stop(self, monkeypatch, blocking_loop):
        monkeypatch.setattr(reminder_scheduler.settings, "reminders_enabled", True)

        start_reminder_scheduler()
        await asyncio.sleep(0)
        await stop_reminder_scheduler()
        start_reminder_scheduler()
        await asyncio.sleep(0)

        assert len(blocking_loop) == 2
        await stop_reminder_scheduler()

    async def test_a_disabled_scheduler_never_starts(self, monkeypatch, blocking_loop):
        monkeypatch.setattr(reminder_scheduler.settings, "reminders_enabled", False)

        start_reminder_scheduler()
        await asyncio.sleep(0)

        assert reminder_scheduler._task is None
        assert blocking_loop == []


class TestSetting:
    def test_reminders_are_on_by_default(self, monkeypatch):
        monkeypatch.delenv("REMINDERS_ENABLED", raising=False)

        assert Settings(_env_file=None, secret_key=STRONG_SECRET).reminders_enabled is True

    def test_the_environment_can_turn_them_off(self, monkeypatch):
        monkeypatch.setenv("REMINDERS_ENABLED", "false")

        assert (
            Settings(_env_file=None, secret_key=STRONG_SECRET).reminders_enabled is False
        )


class TestLifespanWiring:
    async def test_the_scheduler_starts_after_connect_and_stops_before_disconnect(
        self, monkeypatch
    ):
        from app import main

        events = []
        fake_db = MagicMock()
        fake_db.connect = AsyncMock(side_effect=lambda: events.append("connect"))
        fake_db.disconnect = AsyncMock(side_effect=lambda: events.append("disconnect"))
        fake_db.execute_raw = AsyncMock()
        monkeypatch.setattr(main, "db", fake_db)
        monkeypatch.setattr(main.settings, "rate_limit_enabled", False)
        monkeypatch.setattr(main, "setup_logging", lambda *_: None)
        monkeypatch.setattr(
            main, "start_reminder_scheduler", lambda: events.append("start")
        )
        monkeypatch.setattr(
            main,
            "stop_reminder_scheduler",
            AsyncMock(side_effect=lambda: events.append("stop")),
        )
        monkeypatch.setattr(
            main, "drain_pending", AsyncMock(side_effect=lambda: events.append("drain"))
        )

        async with main.lifespan(main.app):
            events.append("serving")

        assert events == [
            "connect",
            "start",
            "serving",
            "stop",
            "drain",
            "disconnect",
        ]
