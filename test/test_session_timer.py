"""The visit timer: start once, end once, never restart.

The therapist taps Start when they reach the patient and End when the work is
done. Nothing schedules or caps the visit from the UI's side, so the backend
carries the rules:

* a visit can be started on its day and only once -- there is no restart;
* only the assigned therapist (or an admin, as support) may run the clock;
* one visit at a time per therapist;
* ending is what completes the visit, so cash settlement, referral payout and
  the patient's notification all hang off the same write;
* a forgotten End is closed by an opportunistic sweep, capped at eight hours,
  because a running visit otherwise holds its slot forever.

These tests call the timer endpoints and the service directly. Every DB call is
mocked, as elsewhere in this suite.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services.session import MAX_VISIT_MINUTES, expire_stale_running_sessions

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_PROFILE, NOW

# MOCK_SESSION's day (2024-06-15) is in the past, so it can be started. The
# future-day rule needs a date the Nepal clock has not reached.

BASE = dict(
    id="session-1",
    therapistId="therapist-1",
    patientId="patient-1",
    date=NOW,
    time="10:00",
    type="HOME_VISIT",
    status="SCHEDULED",
    address="Test Address",
    fee=1500.0,
    notes=None,
    latitude=None,
    longitude=None,
    landmark=None,
    startedAt=None,
    endedAt=None,
    durationMinutes=None,
    plannedMinutes=None,
    createdAt=NOW,
    updatedAt=NOW,
    therapist=MOCK_THERAPIST_PROFILE,
    patient=MOCK_PATIENT,
    familyMember=None,
    review=None,
)


def _session(**over):
    return SimpleNamespace(**{**BASE, **over})


def _now():
    return datetime.now(timezone.utc)


def _running(**over):
    fields = {"status": "IN_PROGRESS", "startedAt": _now() - timedelta(minutes=25)}
    fields.update(over)
    return _session(**fields)


def _queue(mock_db, *rows):
    """Serve ``rows`` in order, then repeat the last one.

    A start/end call reads the session twice -- once to check it and once to
    return the enriched row -- and the background producers may read it again.
    A plain ``return_value`` would answer the first read with the post-write
    row and hide the very state check being tested.
    """
    remaining = list(rows)

    async def lookup(**kwargs):
        return remaining.pop(0) if len(remaining) > 1 else remaining[0]

    mock_db.session.find_unique.side_effect = lookup


@pytest.fixture
def follow_ups():
    """Silence the completion side effects, which have their own tests.

    Patching the names where the router looks them up is enough: it resolves
    them at call time, and `after_status_change` is called directly.
    """
    with (
        patch(
            "app.routers.sessions.notify_session_status_change", new=AsyncMock()
        ) as notify,
        patch(
            "app.routers.sessions.after_status_change",
            new=AsyncMock(return_value=[]),
        ) as settle,
        patch("app.routers.sessions.notify_payment_received", new=AsyncMock()),
    ):
        yield SimpleNamespace(notify=notify, settle=settle)


@pytest.fixture
def ready(mock_db, follow_ups):
    """A mock DB that lets a well-formed timer call succeed."""
    mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
    mock_db.session.update_many.return_value = 1
    mock_db.session.find_first.return_value = None
    mock_db.session.find_many.return_value = []
    mock_db.payment.find_many.return_value = []
    mock_db.setting.find_unique.return_value = None
    return mock_db


class TestStart:

    def test_visit_cannot_be_started_more_than_10_minutes_early(
        self, therapist_client, ready
    ):
        _queue(
            ready,
            _session(
                date=datetime(2026, 11, 22),
                time="15:30",
            ),
        )

        with patch(
            "app.services.session.nepal_now",
            return_value=datetime(2026, 11, 22, 15, 19),
        ):
            response = therapist_client.post(
                "/api/v1/sessions/session-1/start"
            )

        assert response.status_code == 400
        assert "10 minutes" in response.json()["detail"]
        ready.session.update_many.assert_not_awaited()

    def test_visit_can_be_started_within_10_minutes(
        self, therapist_client, ready
    ):
        _queue(
            ready,
            _session(
                date=datetime(2026, 11, 22),
                time="15:30",
            ),
            _running(),
        )
        with patch("app.services.session.nepal_now",return_value=datetime(2026, 11, 22, 15, 20),):
            response = therapist_client.post(
                "/api/v1/sessions/session-1/start"
            )

        assert response.status_code == 200
        ready.session.update_many.assert_awaited()


    @pytest.mark.parametrize(
        "current_time",
        [
            datetime(2026, 11, 22, 15, 30),
            datetime(2026, 11, 22, 16, 0),
        ],
    )
    def test_visit_can_be_started_at_or_after_scheduled_time(
        self,
        therapist_client,
        ready,
        current_time,
    ):
        _queue(
            ready,
            _session(
                date=datetime(2026, 11, 22),
                time="15:30",
            ),
            _running(),
        )

        with patch(
            "app.services.session.nepal_now",
            return_value=current_time,
        ):
            response = therapist_client.post(
                "/api/v1/sessions/session-1/start"
            )

        assert response.status_code == 200



    def test_start_marks_the_visit_running_and_stamps_it(self, therapist_client, ready):
        _queue(ready, _session(), _running())

        response = therapist_client.post("/api/v1/sessions/session-1/start")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "IN_PROGRESS"
        assert body["startedAt"] is not None
        written = ready.session.update_many.await_args
        assert written.kwargs["where"] == {"id": "session-1", "status": "SCHEDULED"}
        assert written.kwargs["data"]["status"] == "IN_PROGRESS"
        assert written.kwargs["data"]["startedAt"] is not None
        assert written.kwargs["data"]["endedAt"] is None
        # Snapshotted from the therapist's working hours, not the request.
        assert written.kwargs["data"]["plannedMinutes"] == 60

    def test_a_running_visit_cannot_be_started_again(self, therapist_client, ready):
        _queue(ready, _running())

        response = therapist_client.post("/api/v1/sessions/session-1/start")

        assert response.status_code == 409
        assert "already been started" in response.json()["detail"]
        ready.session.update_many.assert_not_awaited()

    @pytest.mark.parametrize(
        "status, words",
        [
            ("COMPLETED", "already completed"),
            ("CANCELLED", "was cancelled"),
            ("PENDING_HOLD", "waiting for its payment"),
            ("RESCHEDULE_REQUESTED", "waiting on admin"),
            ("DECLINE_REQUESTED", "waiting on admin"),
        ],
    )
    def test_a_visit_that_is_not_waiting_to_start_is_refused(
        self, therapist_client, ready, status, words
    ):
        _queue(ready, _session(status=status))

        response = therapist_client.post("/api/v1/sessions/session-1/start")

        assert response.status_code == 409
        assert words in response.json()["detail"]
        ready.session.update_many.assert_not_awaited()

    def test_another_therapists_visit_cannot_be_started(
        self, therapist_client, ready
    ):
        _queue(ready, _session(therapistId="therapist-2"))

        response = therapist_client.post("/api/v1/sessions/session-1/start")

        assert response.status_code == 403
        ready.session.update_many.assert_not_awaited()

    def test_a_patient_cannot_run_the_timer(self, patient_client, ready):
        _queue(ready, _session())

        response = patient_client.post("/api/v1/sessions/session-1/start")

        assert response.status_code == 403
        assert "Only a therapist" in response.json()["detail"]
        ready.session.update_many.assert_not_awaited()

    def test_a_later_day_cannot_be_started_yet(self, therapist_client, ready):
        _queue(ready, _session(date=datetime(2099, 7, 1, 10, 0)))

        response = therapist_client.post("/api/v1/sessions/session-1/start")

        assert response.status_code == 400
        assert "scheduled time" in response.json()["detail"]
        ready.session.update_many.assert_not_awaited()

    def test_one_visit_at_a_time(self, therapist_client, ready):
        _queue(ready, _session())
        ready.session.find_first.return_value = _running(id="session-2")

        response = therapist_client.post("/api/v1/sessions/session-1/start")

        assert response.status_code == 409
        assert "already have a visit in progress" in response.json()["detail"]
        ready.session.update_many.assert_not_awaited()

    def test_a_racing_start_loses_and_is_told_so(self, therapist_client, ready):
        # The read said SCHEDULED; by the time the guarded write ran, another
        # tab had started it. The write matched nothing and the fresh read
        # explains why.
        _queue(ready, _session(), _running())
        ready.session.update_many.return_value = 0

        response = therapist_client.post("/api/v1/sessions/session-1/start")

        assert response.status_code == 409
        assert "already been started" in response.json()["detail"]

    def test_an_admin_may_start_any_visit(self, admin_client, ready):
        _queue(ready, _session(), _running())

        response = admin_client.post("/api/v1/sessions/session-1/start")

        assert response.status_code == 200, response.text
        # The ownership and one-at-a-time rules are not applied to support.
        ready.session.find_first.assert_not_awaited()


class TestEnd:
    def test_end_completes_the_visit_and_records_its_length(
        self, therapist_client, ready
    ):
        running = _running(startedAt=_now() - timedelta(minutes=65))
        _queue(ready, running, _session(status="COMPLETED", startedAt=running.startedAt))

        response = therapist_client.post("/api/v1/sessions/session-1/end")

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "COMPLETED"
        written = ready.session.update_many.await_args
        assert written.kwargs["where"] == {
            "id": "session-1",
            "status": "IN_PROGRESS",
        }
        assert written.kwargs["data"]["status"] == "COMPLETED"
        assert written.kwargs["data"]["endedAt"] is not None
        assert 64 <= written.kwargs["data"]["durationMinutes"] <= 66

    def test_end_settles_the_visit_once(self, therapist_client, ready, follow_ups):
        _queue(ready, _running(), _session(status="COMPLETED"))

        response = therapist_client.post("/api/v1/sessions/session-1/end")

        assert response.status_code == 200, response.text
        follow_ups.settle.assert_awaited_once()
        # The referral release runs inside after_status_change (settle).
        follow_ups.notify.assert_called_once()

    def test_a_visit_cannot_end_before_it_starts(self, therapist_client, ready):
        _queue(ready, _session())

        response = therapist_client.post("/api/v1/sessions/session-1/end")

        assert response.status_code == 409
        assert "Start this visit before ending it" in response.json()["detail"]
        ready.session.update_many.assert_not_awaited()

    def test_a_visit_cannot_end_twice(self, therapist_client, ready, follow_ups):
        _queue(ready, _session(status="COMPLETED"))

        response = therapist_client.post("/api/v1/sessions/session-1/end")

        assert response.status_code == 409
        assert "already ended" in response.json()["detail"]
        ready.session.update_many.assert_not_awaited()
        follow_ups.settle.assert_not_awaited()

    def test_another_therapists_visit_cannot_be_ended(self, therapist_client, ready):
        _queue(ready, _running(therapistId="therapist-2"))

        response = therapist_client.post("/api/v1/sessions/session-1/end")

        assert response.status_code == 403
        ready.session.update_many.assert_not_awaited()

    def test_a_racing_end_pays_nothing(self, therapist_client, ready, follow_ups):
        # Two tabs both saw IN_PROGRESS; the second guarded write matched
        # nothing, so it must not settle cash or notify anyone a second time.
        _queue(ready, _running())
        ready.session.update_many.return_value = 0

        response = therapist_client.post("/api/v1/sessions/session-1/end")

        assert response.status_code == 409
        assert "already ended" in response.json()["detail"]
        follow_ups.settle.assert_not_awaited()
        follow_ups.notify.assert_not_called()

    def test_an_admin_may_end_any_visit(self, admin_client, ready):
        _queue(ready, _running(), _session(status="COMPLETED"))

        response = admin_client.post("/api/v1/sessions/session-1/end")

        assert response.status_code == 200, response.text

    async def test_a_row_from_before_the_timer_ends_without_inventing_a_length(
        self, ready
    ):
        from app.services.session import end_session

        legacy = _running(startedAt=None)
        _queue(ready, legacy, _session(status="COMPLETED"))

        session, error = await end_session(
            ready, "session-1", therapist_id="therapist-1"
        )

        assert error is None
        assert session is not None
        written = ready.session.update_many.await_args.kwargs["data"]
        assert written["status"] == "COMPLETED"
        assert "durationMinutes" not in written

    async def test_a_naive_start_instant_is_read_as_utc(self, ready):
        from app.services.session import end_session

        started = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(
            minutes=30
        )
        _queue(ready, _running(startedAt=started), _session(status="COMPLETED"))

        await end_session(ready, "session-1", therapist_id="therapist-1")

        written = ready.session.update_many.await_args.kwargs["data"]
        assert 29 <= written["durationMinutes"] <= 31

    async def test_a_sub_minute_visit_still_counts_as_one_minute(self, ready):
        from app.services.session import end_session

        _queue(ready, _running(startedAt=_now()), _session(status="COMPLETED"))

        await end_session(ready, "session-1", therapist_id="therapist-1")

        assert ready.session.update_many.await_args.kwargs["data"][
            "durationMinutes"
        ] == 1


class TestActive:
    def test_the_running_visit_is_returned(self, therapist_client, ready):
        ready.session.find_first.return_value = _running()

        response = therapist_client.get("/api/v1/sessions/active")

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["id"] == "session-1"
        assert body["status"] == "IN_PROGRESS"
        assert body["startedAt"] is not None

    def test_no_running_visit_is_null(self, therapist_client, ready):
        ready.session.find_first.return_value = None

        response = therapist_client.get("/api/v1/sessions/active")

        assert response.status_code == 200
        assert response.json() is None

    def test_the_active_route_is_not_read_as_a_session_id(
        self, therapist_client, ready
    ):
        # `/sessions/active` must win over `/sessions/{session_id}`. If the
        # order ever slips, this becomes a 404 for a session called "active".
        ready.session.find_first.return_value = _running()

        response = therapist_client.get("/api/v1/sessions/active")

        assert response.status_code == 200
        assert response.json()["id"] == "session-1"

    def test_a_patient_has_no_active_visit(self, patient_client, ready):
        response = patient_client.get("/api/v1/sessions/active")

        assert response.status_code == 403
        assert "Only a therapist" in response.json()["detail"]


class TestGenericUpdateIsNotATimer:
    """The generic PUT used to complete a visit without one ever starting.

    That wrote no timestamps, skipped the one-visit-at-a-time rule, and could
    mark an unpaid cash booking as received. Therapists now have no way through
    it; admins keep the override for support.
    """

    @pytest.mark.parametrize("status", ["COMPLETED", "IN_PROGRESS"])
    def test_a_therapist_cannot_move_a_visit_through_put(
        self, therapist_client, ready, status
    ):
        _queue(ready, _session())

        response = therapist_client.put(
            "/api/v1/sessions/session-1", json={"status": status}
        )

        assert response.status_code == 409
        assert "Use Start session" in response.json()["detail"]
        ready.session.update.assert_not_awaited()

    def test_a_patient_cannot_cancel_a_running_visit(self, patient_client, ready):
        # The UI hides Cancel while the clock runs, but the API must hold too:
        # cancelling mid-visit would leave `startedAt` set with no end and drop
        # the visit out of the therapist's timer.
        _queue(ready, _running())

        response = patient_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )

        assert response.status_code == 409
        assert "in progress" in response.json()["detail"]
        ready.session.update.assert_not_awaited()

    def test_a_therapist_cannot_cancel_a_running_visit(self, therapist_client, ready):
        _queue(ready, _running())

        response = therapist_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )

        assert response.status_code == 409
        assert "in progress" in response.json()["detail"]
        ready.session.update.assert_not_awaited()

    def test_an_admin_may_still_cancel_a_running_visit(self, admin_client, ready):
        _queue(ready, _running())
        ready.session.update.return_value = _session(
            status="CANCELLED", startedAt=_running().startedAt
        )

        response = admin_client.put(
            "/api/v1/sessions/session-1", json={"status": "CANCELLED"}
        )

        assert response.status_code == 200
        assert response.json()["status"] == "CANCELLED"


class TestTheStaleVisitSweep:
    async def test_a_visit_forgotten_overnight_is_closed_at_the_cap(self, mock_db):
        stale = _running(startedAt=_now() - timedelta(hours=9))
        mock_db.session.find_many.return_value = [stale]
        mock_db.session.update_many.return_value = 1

        with patch(
            "app.services.session_lifecycle.after_status_change",
            new=AsyncMock(return_value=[]),
        ) as settle:
            closed = await expire_stale_running_sessions(mock_db)

        assert closed == 1
        written = mock_db.session.update_many.await_args.kwargs["data"]
        assert written["status"] == "COMPLETED"
        # The cap, not the wall clock: an abandoned visit must not read as a
        # 14-hour session.
        assert written["durationMinutes"] == MAX_VISIT_MINUTES
        assert written["endedAt"] - written["startedAt"] == timedelta(
            minutes=MAX_VISIT_MINUTES
        )
        settle.assert_awaited_once()

    async def test_a_row_from_before_the_timer_is_closed_without_a_length(
        self, mock_db
    ):
        # Seeded/legacy rows can be IN_PROGRESS with no start instant. A cutoff
        # on `startedAt` would skip them, and they would block their therapist's
        # "one visit at a time" rule forever.
        legacy = _running(startedAt=None)
        mock_db.session.find_many.return_value = [legacy]
        mock_db.session.update_many.return_value = 1

        with patch(
            "app.services.session_lifecycle.after_status_change",
            new=AsyncMock(return_value=[]),
        ):
            closed = await expire_stale_running_sessions(mock_db)

        assert closed == 1
        # The null branch must be part of the query, not just a post-filter.
        where = mock_db.session.find_many.await_args.kwargs["where"]
        assert {"startedAt": None} in where["OR"]
        written = mock_db.session.update_many.await_args.kwargs["data"]
        assert written["status"] == "COMPLETED"
        # No clock ever ran on it, so there is no honest length to write.
        assert "durationMinutes" not in written
        assert "startedAt" not in written

    async def test_a_visit_inside_the_cap_is_left_running(self, mock_db):
        mock_db.session.find_many.return_value = []

        closed = await expire_stale_running_sessions(mock_db)

        assert closed == 0
        mock_db.session.update_many.assert_not_awaited()

    async def test_a_broken_sweep_never_breaks_the_screen(self, mock_db):
        mock_db.session.find_many.side_effect = RuntimeError("db down")

        closed = await expire_stale_running_sessions(mock_db)

        assert closed == 0
