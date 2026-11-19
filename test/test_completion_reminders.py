"""SCRUM-130: the therapist's "did this visit happen?" nudge.

Runs in the same in-process scheduler as the visit reminders and claims through
the same `SessionReminder` table.
"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from prisma.errors import UniqueViolationError

from app.services import reminder_scheduler, reminders
from app.services.notification_events import NotificationType
from app.services.reminders import (
    COMPLETE_SLOT_KEY,
    ReminderKind,
    due_kind,
    run_completion_reminder_pass,
)

from .test_notification_events import by_type, session_feed_ready, SESSION_WITH_PARTIES

# Nepal wall-clock "now"; 10:00 on the 17th is 04:15 UTC.
NOW = datetime(2026, 11, 17, 10, 0, 0)
NOW_UTC = datetime(2026, 11, 17, 4, 15, tzinfo=timezone.utc)
TODAY = datetime(2026, 11, 17)


def _unique_violation():
    return UniqueViolationError({"error": "Unique constraint failed"})


def _scheduled(session_id="session-1", day=TODAY, time="09:30"):
    return SimpleNamespace(
        id=session_id, date=day, time=time, status="SCHEDULED", startedAt=None
    )


def _running(session_id="session-2", started=NOW_UTC - timedelta(hours=4, minutes=1)):
    return SimpleNamespace(
        id=session_id,
        date=TODAY,
        time="05:00",
        status="IN_PROGRESS",
        startedAt=started,
    )


def _serve(mock_db, scheduled=(), running=()):
    async def find_many(**kwargs):
        status = kwargs["where"]["status"]
        return list(scheduled if status == "SCHEDULED" else running)

    mock_db.session.find_many.side_effect = find_many


@pytest.fixture(autouse=True)
def _fresh_purge_clock(monkeypatch):
    monkeypatch.setattr(reminders, "_last_purge", None)


@pytest.fixture
def notify(monkeypatch):
    fake = AsyncMock()
    monkeypatch.setattr(reminders, "notify_complete_reminder", fake)
    return fake


class TestWhoIsNudged:
    async def test_a_visit_still_scheduled_30_minutes_after_its_start(self, mock_db, notify):
        _serve(mock_db, scheduled=[_scheduled(time="09:30")])  # started 30 min ago

        assert await run_completion_reminder_pass(mock_db, now=NOW) == 1

        assert mock_db.sessionreminder.create.await_args.kwargs["data"] == {
            "sessionId": "session-1",
            "kind": "COMPLETE",
            "slotKey": "COMPLETE",
        }
        notify.assert_awaited_once_with(mock_db, "session-1")

    @pytest.mark.parametrize(
        ("time", "due"),
        [
            ("09:31", False),  # 29 minutes in
            ("09:30", True),  # exactly 30
            ("09:00", True),
            ("10:00", False),  # just starting
            ("11:00", False),  # later today
        ],
    )
    async def test_the_thirty_minute_line(self, mock_db, notify, time, due):
        _serve(mock_db, scheduled=[_scheduled(time=time)])

        assert await run_completion_reminder_pass(mock_db, now=NOW) == (1 if due else 0)

    async def test_a_visit_from_yesterday_still_counts_for_a_day(self, mock_db, notify):
        yesterday = TODAY - timedelta(days=1)
        _serve(
            mock_db,
            scheduled=[
                _scheduled("a", yesterday, "11:00"),  # 23 h ago
                _scheduled("b", yesterday, "09:59"),  # just past 24 h
                _scheduled("c", yesterday, "09:00"),  # 25 h ago
            ],
        )

        assert await run_completion_reminder_pass(mock_db, now=NOW) == 1
        notify.assert_awaited_once_with(mock_db, "a")

    async def test_a_visit_with_an_unreadable_time_is_skipped(self, mock_db, notify):
        _serve(mock_db, scheduled=[_scheduled(time="soon"), _scheduled("ok", time="09:00")])

        assert await run_completion_reminder_pass(mock_db, now=NOW) == 1

    @pytest.mark.parametrize(
        ("started", "due"),
        [
            (NOW_UTC - timedelta(hours=4, minutes=1), True),
            (NOW_UTC - timedelta(hours=4), True),
            (NOW_UTC - timedelta(hours=3, minutes=59), False),
            (NOW_UTC - timedelta(minutes=5), False),
            (None, False),
            # A naive stored instant is already UTC.
            ((NOW_UTC - timedelta(hours=5)).replace(tzinfo=None), True),
            ((NOW_UTC - timedelta(hours=1)).replace(tzinfo=None), False),
        ],
    )
    async def test_a_visit_running_more_than_four_hours(self, mock_db, notify, started, due):
        _serve(mock_db, running=[_running(started=started)])

        assert await run_completion_reminder_pass(mock_db, now=NOW) == (1 if due else 0)

    async def test_only_the_right_sessions_are_picked_out_of_a_mixed_day(self, mock_db, notify):
        _serve(
            mock_db,
            scheduled=[
                _scheduled("late", time="09:00"),
                _scheduled("early", time="09:45"),
                _scheduled("future", time="12:00"),
            ],
            running=[_running("long"), _running("short", NOW_UTC - timedelta(hours=1))],
        )

        assert await run_completion_reminder_pass(mock_db, now=NOW) == 2

        assert {c.args[1] for c in notify.await_args_list} == {"late", "long"}

    async def test_the_queries_are_bounded(self, mock_db, notify):
        _serve(mock_db)

        await run_completion_reminder_pass(mock_db, now=NOW)

        wheres = [c.kwargs["where"] for c in mock_db.session.find_many.await_args_list]
        assert {
            "status": "SCHEDULED",
            "date": {"gte": datetime(2026, 11, 16), "lt": datetime(2026, 11, 18)},
        } in wheres
        assert {
            "status": "IN_PROGRESS",
            "startedAt": {"lt": NOW_UTC - timedelta(hours=4)},
        } in wheres

    async def test_nothing_due_reads_no_claims(self, mock_db, notify):
        _serve(mock_db)

        assert await run_completion_reminder_pass(mock_db, now=NOW) == 0
        mock_db.sessionreminder.find_many.assert_not_awaited()

    async def test_the_clock_defaults_to_nepal_now(self, mock_db, notify, monkeypatch):
        monkeypatch.setattr(reminders, "nepal_now", lambda: NOW)
        _serve(mock_db, scheduled=[_scheduled()])

        assert await run_completion_reminder_pass(mock_db) == 1


class TestOnlyOnce:
    async def test_the_pass_repeating_every_minute_sends_once(self, mock_db, notify):
        claimed = set()

        async def claim(*, data):
            key = (data["sessionId"], data["kind"], data["slotKey"])
            if key in claimed:
                raise _unique_violation()
            claimed.add(key)

        async def existing(**_kwargs):
            return [
                SimpleNamespace(sessionId=s, kind=k, slotKey=slot) for s, k, slot in claimed
            ]

        mock_db.sessionreminder.create.side_effect = claim
        mock_db.sessionreminder.find_many.side_effect = existing
        _serve(mock_db, scheduled=[_scheduled()], running=[_running()])

        counts = [
            await run_completion_reminder_pass(mock_db, now=NOW + timedelta(minutes=i))
            for i in range(5)
        ]

        assert counts == [2, 0, 0, 0, 0]
        assert notify.await_count == 2

    async def test_a_settled_nudge_costs_no_insert(self, mock_db, notify):
        mock_db.sessionreminder.find_many.return_value = [
            SimpleNamespace(sessionId="session-1", kind="COMPLETE", slotKey=COMPLETE_SLOT_KEY)
        ]
        _serve(mock_db, scheduled=[_scheduled()])

        assert await run_completion_reminder_pass(mock_db, now=NOW) == 0
        mock_db.sessionreminder.create.assert_not_awaited()
        notify.assert_not_awaited()

    async def test_a_claim_lost_to_another_process_sends_nothing(self, mock_db, notify):
        mock_db.sessionreminder.create.side_effect = _unique_violation()
        _serve(mock_db, scheduled=[_scheduled()])

        assert await run_completion_reminder_pass(mock_db, now=NOW) == 0
        notify.assert_not_awaited()

    async def test_the_claim_does_not_depend_on_the_slot(self, mock_db, notify):
        # A visit moved after being nudged is the same session: not nudged again.
        mock_db.sessionreminder.find_many.return_value = [
            SimpleNamespace(sessionId="session-1", kind="COMPLETE", slotKey=COMPLETE_SLOT_KEY)
        ]
        _serve(mock_db, scheduled=[_scheduled(time="09:00")])

        assert await run_completion_reminder_pass(mock_db, now=NOW) == 0

    async def test_a_visit_reminder_claim_does_not_block_the_nudge(self, mock_db, notify):
        mock_db.sessionreminder.find_many.return_value = [
            SimpleNamespace(sessionId="session-1", kind="H1", slotKey="2026-11-17T09:30"),
            SimpleNamespace(sessionId="session-1", kind="H24", slotKey="2026-11-17T09:30"),
        ]
        _serve(mock_db, scheduled=[_scheduled()])

        assert await run_completion_reminder_pass(mock_db, now=NOW) == 1

    async def test_a_cancel_after_the_claim_gives_it_back(self, mock_db, notify):
        notify.side_effect = asyncio.CancelledError
        _serve(mock_db, scheduled=[_scheduled()])

        with pytest.raises(asyncio.CancelledError):
            await run_completion_reminder_pass(mock_db, now=NOW)

        mock_db.sessionreminder.delete_many.assert_awaited_once_with(
            where={"sessionId": "session-1", "kind": "COMPLETE", "slotKey": "COMPLETE"}
        )


class TestFailures:
    async def test_one_failing_session_does_not_stop_the_rest(self, mock_db, notify):
        notify.side_effect = [RuntimeError("boom"), None]
        _serve(mock_db, scheduled=[_scheduled("a", time="09:00"), _scheduled("b", time="09:00")])

        assert await run_completion_reminder_pass(mock_db, now=NOW) == 1

    async def test_a_dead_database_raises_for_the_scheduler_to_log(self, mock_db, notify):
        mock_db.session.find_many.side_effect = RuntimeError("db down")

        with pytest.raises(RuntimeError):
            await run_completion_reminder_pass(mock_db, now=NOW)


class TestRegistry:
    def test_the_nudge_has_its_own_kind_and_type(self):
        assert ReminderKind.COMPLETE.value == "COMPLETE"
        assert (
            reminders.TYPE_BY_KIND[ReminderKind.COMPLETE]
            is NotificationType.SESSION_COMPLETE_REMINDER
        )

    def test_the_visit_windows_never_produce_it(self):
        start = NOW + timedelta(minutes=45)
        for seconds in range(0, 25 * 3600, 60):
            assert due_kind(NOW + timedelta(seconds=seconds), NOW) is not ReminderKind.COMPLETE
        assert due_kind(start, NOW) is ReminderKind.H1


class TestWithTheRealProducer:
    async def test_only_the_therapist_gets_a_feed_row(self, mock_db):
        session_feed_ready(mock_db)
        mock_db.sessionreminder.find_many.return_value = []
        _serve(mock_db, scheduled=[_scheduled(time="09:30")])

        assert await run_completion_reminder_pass(mock_db, now=NOW) == 1

        rows = by_type(mock_db, NotificationType.SESSION_COMPLETE_REMINDER)
        assert [r["userId"] for r in rows] == ["therapist-user-1"]
        assert rows[0]["refType"] == "SESSION"
        assert rows[0]["refId"] == "session-1"
        assert rows[0]["title"] == "Did your visit happen?"
        assert rows[0]["body"] == (
            f"Did your visit with {SESSION_WITH_PARTIES.patient.name} happen? Start it or "
            "mark it completed, otherwise the patient sees it as no response."
        )


class TestSchedulerRunsBothPasses:
    async def test_each_loop_turn_runs_the_visit_pass_and_the_completion_pass(
        self, monkeypatch
    ):
        visit = AsyncMock(return_value=0)
        nudge = AsyncMock(return_value=0)
        monkeypatch.setattr(reminder_scheduler, "run_reminder_pass", visit)
        monkeypatch.setattr(reminder_scheduler, "run_completion_reminder_pass", nudge)
        database = MagicMock()
        slept = []

        async def sleep(seconds):
            slept.append(seconds)
            if len(slept) >= 2:
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await reminder_scheduler.reminder_loop(database, sleep)

        assert visit.await_count == nudge.await_count == 2
        nudge.assert_awaited_with(database)

    async def test_a_failing_completion_pass_does_not_stop_the_loop(self, monkeypatch, caplog):
        visit = AsyncMock(return_value=0)
        nudge = AsyncMock(side_effect=RuntimeError("db down"))
        monkeypatch.setattr(reminder_scheduler, "run_reminder_pass", visit)
        monkeypatch.setattr(reminder_scheduler, "run_completion_reminder_pass", nudge)
        slept = []

        async def sleep(seconds):
            slept.append(seconds)
            if len(slept) >= 2:
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await reminder_scheduler.reminder_loop(MagicMock(), sleep)

        assert visit.await_count == 2
        assert "completion reminder pass failed" in caplog.text

    async def test_a_failing_visit_pass_does_not_skip_the_completion_pass(self, monkeypatch):
        visit = AsyncMock(side_effect=RuntimeError("db down"))
        nudge = AsyncMock(return_value=0)
        monkeypatch.setattr(reminder_scheduler, "run_reminder_pass", visit)
        monkeypatch.setattr(reminder_scheduler, "run_completion_reminder_pass", nudge)

        async def sleep(_seconds):
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await reminder_scheduler.reminder_loop(MagicMock(), sleep)

        nudge.assert_awaited_once()
