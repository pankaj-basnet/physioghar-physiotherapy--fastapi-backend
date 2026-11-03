"""The reminder pass: window math (pure), claiming, sending, housekeeping."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from prisma.errors import UniqueViolationError

from app.services import reminders
from app.services.notification_events import NotificationType
from app.services.reminders import (
    ReminderKind,
    due_kind,
    run_reminder_pass,
    slot_key,
    slot_start,
)

from .test_notification_events import by_type, session_feed_ready, SESSION_WITH_PARTIES

NOW = datetime(2026, 11, 4, 10, 0, 0)
H24, H1 = ReminderKind.H24, ReminderKind.H1


def _unique_violation():
    return UniqueViolationError({"error": "Unique constraint failed"})


class TestDueKind:
    @pytest.mark.parametrize(
        ("until_visit", "expected"),
        [
            (timedelta(hours=24, seconds=1), None),
            (timedelta(hours=24), H24),
            (timedelta(hours=23, minutes=30), H24),
            (timedelta(hours=23, seconds=1), H24),
            (timedelta(hours=23), None),
            (timedelta(hours=12), None),
            (timedelta(minutes=61), None),
            (timedelta(minutes=60, seconds=1), None),
            (timedelta(minutes=60), H1),
            (timedelta(minutes=45), H1),
            (timedelta(minutes=30, seconds=1), H1),
            (timedelta(minutes=30), None),
            (timedelta(minutes=5), None),
            (timedelta(0), None),
            (timedelta(minutes=-10), None),
        ],
    )
    def test_windows_and_their_boundaries(self, until_visit, expected):
        assert due_kind(NOW + until_visit, NOW) == expected

    def test_a_visit_just_after_midnight_is_reminded_the_evening_before(self):
        visit = datetime(2026, 11, 5, 0, 30)

        assert due_kind(visit, datetime(2026, 11, 4, 0, 30)) is H24
        assert due_kind(visit, datetime(2026, 11, 4, 0, 29)) is None
        assert due_kind(visit, datetime(2026, 11, 4, 1, 30)) is None
        assert due_kind(visit, datetime(2026, 11, 4, 23, 30)) is H1
        assert due_kind(visit, datetime(2026, 11, 4, 23, 15)) is None

    def test_the_one_hour_reminder_crosses_midnight(self):
        visit = datetime(2026, 11, 5, 0, 10)

        assert due_kind(visit, datetime(2026, 11, 4, 23, 10)) is H1
        assert due_kind(visit, datetime(2026, 11, 4, 23, 20)) is H1
        assert due_kind(visit, datetime(2026, 11, 4, 23, 45)) is None

    def test_a_visit_five_hours_out_waits_for_its_one_hour_window(self):
        visit = NOW + timedelta(hours=5)

        assert due_kind(visit, NOW) is None
        assert due_kind(visit, visit - timedelta(minutes=50)) is H1

    def test_the_windows_never_overlap(self):
        for seconds in range(0, 25 * 3600, 30):
            remaining = timedelta(seconds=seconds)
            hits = [
                kind
                for kind, longer, shorter in reminders.WINDOWS
                if longer < remaining <= shorter
            ]
            assert len(hits) <= 1


class TestSlot:
    def test_start_combines_the_stored_date_and_the_time_string(self):
        stored = datetime(2026, 11, 5, 0, 0, tzinfo=timezone.utc)

        assert slot_start(stored, "09:30") == datetime(2026, 11, 5, 9, 30)
        assert slot_start(date(2026, 11, 5), "09:30") == datetime(2026, 11, 5, 9, 30)

    @pytest.mark.parametrize("bad", ["", "9am", "25:00", None])
    def test_an_unparseable_time_has_no_start(self, bad):
        assert slot_start(date(2026, 11, 5), bad) is None

    def test_the_key_is_date_and_time(self):
        assert slot_key(datetime(2026, 11, 5), "09:30") == "2026-11-05T09:30"

    def test_a_moved_visit_has_a_new_key(self):
        original = slot_key(datetime(2026, 11, 5), "09:30")

        assert slot_key(datetime(2026, 11, 6), "09:30") != original
        assert slot_key(datetime(2026, 11, 5), "10:30") != original


def _session(session_id="session-1", day=datetime(2026, 11, 5), time="10:00"):
    return SimpleNamespace(id=session_id, date=day, time=time, status="SCHEDULED")


# 10:00 tomorrow is exactly 24 hours after NOW.
DUE_24H = _session()


@pytest.fixture(autouse=True)
def _fresh_purge_clock(monkeypatch):
    monkeypatch.setattr(reminders, "_last_purge", None)


@pytest.fixture
def notify(monkeypatch):
    fake = AsyncMock()
    monkeypatch.setattr(reminders, "notify_session_reminder", fake)
    return fake


class TestRunReminderPass:
    async def test_a_due_visit_is_claimed_then_both_sides_are_told(
        self, mock_db, notify
    ):
        order = []
        mock_db.session.find_many.return_value = [DUE_24H]
        mock_db.sessionreminder.create.side_effect = lambda **kw: order.append("claim")
        notify.side_effect = lambda *a, **kw: order.append("notify")

        sent = await run_reminder_pass(mock_db, now=NOW)

        assert sent == 1
        assert order == ["claim", "notify"]
        assert mock_db.sessionreminder.create.await_args.kwargs["data"] == {
            "sessionId": "session-1",
            "kind": "H24",
            "slotKey": "2026-11-05T10:00",
        }
        notify.assert_awaited_once_with(
            mock_db, "session-1", NotificationType.SESSION_REMINDER_24H
        )

    async def test_the_one_hour_reminder_uses_its_own_type(self, mock_db, notify):
        mock_db.session.find_many.return_value = [
            _session(day=datetime(2026, 11, 4), time="10:45")
        ]

        assert await run_reminder_pass(mock_db, now=NOW) == 1
        notify.assert_awaited_once_with(
            mock_db, "session-1", NotificationType.SESSION_REMINDER_1H
        )
        assert mock_db.sessionreminder.create.await_args.kwargs["data"]["kind"] == "H1"

    async def test_a_visit_outside_every_window_is_left_alone(self, mock_db, notify):
        mock_db.session.find_many.return_value = [
            _session(day=datetime(2026, 11, 4), time="15:00"),
            _session("session-2", day=datetime(2026, 11, 4), time="10:20"),
            _session("session-3", day=datetime(2026, 11, 5), time="10:01"),
        ]

        assert await run_reminder_pass(mock_db, now=NOW) == 0
        mock_db.sessionreminder.create.assert_not_awaited()
        notify.assert_not_awaited()

    async def test_an_already_claimed_reminder_is_skipped(self, mock_db, notify):
        mock_db.session.find_many.return_value = [DUE_24H]
        mock_db.sessionreminder.create.side_effect = _unique_violation()

        assert await run_reminder_pass(mock_db, now=NOW) == 0
        notify.assert_not_awaited()

    async def test_running_the_pass_twice_sends_once(self, mock_db, notify):
        claimed = set()

        async def claim(*, data):
            key = (data["sessionId"], data["kind"], data["slotKey"])
            if key in claimed:
                raise _unique_violation()
            claimed.add(key)

        mock_db.session.find_many.return_value = [DUE_24H]
        mock_db.sessionreminder.create.side_effect = claim

        first = await run_reminder_pass(mock_db, now=NOW)
        second = await run_reminder_pass(mock_db, now=NOW + timedelta(minutes=1))

        assert (first, second) == (1, 0)
        notify.assert_awaited_once()

    async def test_a_settled_reminder_costs_no_insert_attempt(self, mock_db, notify):
        claimed = set()

        async def claim(*, data):
            key = (data["sessionId"], data["kind"], data["slotKey"])
            claimed.add(key)

        async def existing(*, where):
            return [
                SimpleNamespace(sessionId=s, kind=k, slotKey=sk)
                for s, k, sk in claimed
                if s in where["sessionId"]["in"]
            ]

        mock_db.session.find_many.return_value = [DUE_24H]
        mock_db.sessionreminder.create.side_effect = claim
        mock_db.sessionreminder.find_many.side_effect = existing

        await run_reminder_pass(mock_db, now=NOW)
        for minute in range(1, 30):
            await run_reminder_pass(mock_db, now=NOW + timedelta(minutes=minute))

        assert mock_db.sessionreminder.create.await_count == 1
        notify.assert_awaited_once()

    async def test_existing_claims_are_read_in_one_query_for_the_due_visits(
        self, mock_db, notify
    ):
        outside = _session("session-3", day=datetime(2026, 11, 5), time="10:01")
        mock_db.session.find_many.return_value = [DUE_24H, _session("session-2"), outside]
        mock_db.sessionreminder.find_many.return_value = []

        await run_reminder_pass(mock_db, now=NOW)

        mock_db.sessionreminder.find_many.assert_awaited_once_with(
            where={"sessionId": {"in": ["session-1", "session-2"]}}
        )

    async def test_a_claim_for_another_kind_or_slot_does_not_block(
        self, mock_db, notify
    ):
        mock_db.session.find_many.return_value = [DUE_24H]
        mock_db.sessionreminder.find_many.return_value = [
            SimpleNamespace(sessionId="session-1", kind="H1", slotKey="2026-11-05T10:00"),
            SimpleNamespace(sessionId="session-1", kind="H24", slotKey="2026-11-05T09:00"),
        ]

        assert await run_reminder_pass(mock_db, now=NOW) == 1

    async def test_claims_are_not_read_when_nothing_is_due(self, mock_db, notify):
        mock_db.session.find_many.return_value = [
            _session(day=datetime(2026, 11, 4), time="15:00")
        ]

        await run_reminder_pass(mock_db, now=NOW)

        mock_db.sessionreminder.find_many.assert_not_awaited()

    async def test_a_visit_first_seen_inside_a_window_is_reminded_on_the_next_pass(
        self, mock_db, notify
    ):
        booked_inside_the_h24_window = _session(
            day=datetime(2026, 11, 5), time="09:30"
        )
        mock_db.session.find_many.return_value = []
        assert await run_reminder_pass(mock_db, now=NOW - timedelta(minutes=1)) == 0

        mock_db.session.find_many.return_value = [booked_inside_the_h24_window]
        sent = await run_reminder_pass(mock_db, now=NOW)

        assert sent == 1
        notify.assert_awaited_once_with(
            mock_db, "session-1", NotificationType.SESSION_REMINDER_24H
        )

    async def test_a_cancel_after_the_claim_releases_it_and_propagates(
        self, mock_db, notify
    ):
        mock_db.session.find_many.return_value = [DUE_24H]
        notify.side_effect = asyncio.CancelledError()

        with pytest.raises(asyncio.CancelledError):
            await run_reminder_pass(mock_db, now=NOW)

        mock_db.sessionreminder.delete_many.assert_awaited_once_with(
            where={
                "sessionId": "session-1",
                "kind": "H24",
                "slotKey": "2026-11-05T10:00",
            }
        )

    async def test_a_cancel_survives_a_failing_release(self, mock_db, notify):
        mock_db.session.find_many.return_value = [DUE_24H]
        notify.side_effect = asyncio.CancelledError()
        mock_db.sessionreminder.delete_many.side_effect = RuntimeError("db closed")

        with pytest.raises(asyncio.CancelledError):
            await run_reminder_pass(mock_db, now=NOW)

    async def test_a_failed_send_keeps_the_claim(self, mock_db, notify):
        mock_db.session.find_many.return_value = [DUE_24H]
        notify.side_effect = RuntimeError("feed is down")

        await run_reminder_pass(mock_db, now=NOW)

        for call in mock_db.sessionreminder.delete_many.await_args_list:
            assert "sessionId" not in call.kwargs["where"]

    async def test_a_rescheduled_visit_is_reminded_again(self, mock_db, notify):
        claimed = set()

        async def claim(*, data):
            key = (data["sessionId"], data["kind"], data["slotKey"])
            if key in claimed:
                raise _unique_violation()
            claimed.add(key)

        mock_db.sessionreminder.create.side_effect = claim
        mock_db.session.find_many.return_value = [DUE_24H]
        await run_reminder_pass(mock_db, now=NOW)

        moved = _session(day=datetime(2026, 11, 5), time="10:30")
        mock_db.session.find_many.return_value = [moved]
        sent = await run_reminder_pass(mock_db, now=NOW + timedelta(minutes=30))

        assert sent == 1
        assert notify.await_count == 2

    async def test_one_failing_session_does_not_stop_the_pass(self, mock_db, notify):
        second = _session("session-2")
        mock_db.session.find_many.return_value = [DUE_24H, second]

        async def claim(*, data):
            if data["sessionId"] == "session-1":
                raise RuntimeError("database hiccup")

        mock_db.sessionreminder.create.side_effect = claim

        assert await run_reminder_pass(mock_db, now=NOW) == 1
        notify.assert_awaited_once_with(
            mock_db, "session-2", NotificationType.SESSION_REMINDER_24H
        )

    async def test_a_failing_notification_does_not_stop_the_pass(self, mock_db, notify):
        mock_db.session.find_many.return_value = [DUE_24H, _session("session-2")]
        notify.side_effect = [RuntimeError("feed is down"), None]

        assert await run_reminder_pass(mock_db, now=NOW) == 1

    async def test_a_session_with_a_bad_time_is_skipped(self, mock_db, notify):
        mock_db.session.find_many.return_value = [_session(time="soon"), DUE_24H]

        assert await run_reminder_pass(mock_db, now=NOW) == 1

    async def test_only_scheduled_visits_in_a_bounded_date_range_are_queried(
        self, mock_db, notify
    ):
        mock_db.session.find_many.return_value = []

        await run_reminder_pass(mock_db, now=datetime(2026, 11, 4, 23, 59))

        where = mock_db.session.find_many.await_args.kwargs["where"]
        assert where == {
            "status": "SCHEDULED",
            "date": {
                "gte": datetime(2026, 11, 4),
                "lt": datetime(2026, 11, 6),
            },
        }

    async def test_the_clock_defaults_to_nepal_now(self, mock_db, notify, monkeypatch):
        monkeypatch.setattr(reminders, "nepal_now", lambda: NOW)
        mock_db.session.find_many.return_value = [DUE_24H]

        assert await run_reminder_pass(mock_db) == 1

    async def test_a_dead_database_raises_for_the_scheduler_to_log(self, mock_db, notify):
        mock_db.session.find_many.side_effect = RuntimeError("db down")

        with pytest.raises(RuntimeError):
            await run_reminder_pass(mock_db, now=NOW)


class TestHousekeeping:
    async def test_week_old_claims_are_deleted(self, mock_db, notify):
        mock_db.session.find_many.return_value = []

        await run_reminder_pass(mock_db, now=NOW)

        cutoff = mock_db.sessionreminder.delete_many.await_args.kwargs["where"][
            "createdAt"
        ]["lt"]
        # NOW is Nepal wall-clock (UTC+5:45): seven days before it as an instant.
        assert cutoff == datetime(2026, 10, 28, 4, 15, tzinfo=timezone.utc)

    async def test_cleanup_runs_at_most_once_an_hour(self, mock_db, notify):
        mock_db.session.find_many.return_value = []

        await run_reminder_pass(mock_db, now=NOW)
        await run_reminder_pass(mock_db, now=NOW + timedelta(minutes=59))
        assert mock_db.sessionreminder.delete_many.await_count == 1

        await run_reminder_pass(mock_db, now=NOW + timedelta(minutes=60))
        assert mock_db.sessionreminder.delete_many.await_count == 2

    async def test_a_failed_cleanup_does_not_fail_the_pass(self, mock_db, notify):
        mock_db.session.find_many.return_value = [DUE_24H]
        mock_db.sessionreminder.delete_many.side_effect = RuntimeError("locked")

        assert await run_reminder_pass(mock_db, now=NOW) == 1


class TestWithTheRealProducer:
    async def test_patient_and_therapist_each_get_a_reminder_feed_row(self, mock_db):
        session_feed_ready(mock_db)
        mock_db.session.find_many.return_value = [
            SimpleNamespace(
                id=SESSION_WITH_PARTIES.id,
                date=datetime(2026, 11, 5),
                time="10:00",
                status="SCHEDULED",
            )
        ]

        sent = await run_reminder_pass(mock_db, now=NOW)

        rows = by_type(mock_db, NotificationType.SESSION_REMINDER_24H)
        assert sent == 1
        assert {row["userId"] for row in rows} == {"patient-1", "therapist-user-1"}
        assert {row["refType"] for row in rows} == {"SESSION"}
        assert {row["refId"] for row in rows} == {"session-1"}
        assert {row["title"] for row in rows} == {"Visit tomorrow"}
