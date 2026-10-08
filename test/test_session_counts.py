"""DATA-01: a patient's session counts mean the same thing everywhere.

The app's Account screen, its Recovery screen and the web overview all read
these numbers; QA found 20 vs 10 completed and 0 vs 9 upcoming between them.
"""

from datetime import datetime
from types import SimpleNamespace

from app.services.patient import ACTIVE_STATUSES, get_patient_dashboard

from .conftest import MOCK_PATIENT


async def _dashboard(mock_db, *, counts=(30, 10, 2), upcoming_rows=()):
    mock_db.user.find_unique.return_value = MOCK_PATIENT
    mock_db.session.count.side_effect = list(counts)
    mock_db.session.find_many.return_value = list(upcoming_rows)
    return await get_patient_dashboard(mock_db, "patient-1")


def _count_where(mock_db, n):
    return mock_db.session.count.await_args_list[n].kwargs["where"]


class TestCounts:
    async def test_total_is_real_bookings(self, mock_db):
        await _dashboard(mock_db)
        where = _count_where(mock_db, 0)
        assert where["status"] == {"notIn": ["CANCELLED", "PENDING_HOLD"]}

    async def test_completed_is_marked_complete(self, mock_db):
        await _dashboard(mock_db)
        assert _count_where(mock_db, 1)["status"] == "COMPLETED"

    async def test_upcoming_is_still_on_and_not_in_the_past(self, mock_db):
        await _dashboard(mock_db)
        where = _count_where(mock_db, 2)
        assert where["status"] == {"in": ACTIVE_STATUSES}
        today = where["date"]["gte"]
        assert (today.hour, today.minute) == (0, 0)

    async def test_numbers_are_passed_through(self, mock_db):
        data = await _dashboard(mock_db, counts=(36, 10, 0))
        assert (data["totalSessions"], data["completedSessions"], data["upcomingSessions"]) == (36, 10, 0)


class TestNextSession:
    async def test_skips_a_visit_that_already_started_today(self, mock_db):
        start = datetime(2020, 1, 1)  # long gone, whatever the clock
        past = SimpleNamespace(
            id="s-old", therapistId="t1", date=start, time="09:00",
            type="HOME_VISIT", status="SCHEDULED",
        )
        future = SimpleNamespace(
            id="s-new", therapistId="t1", date=datetime(2099, 1, 1), time="09:00",
            type="HOME_VISIT", status="SCHEDULED",
        )
        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            name="Dr. Rai", mediaUrls=None
        )
        data = await _dashboard(mock_db, upcoming_rows=(past, future))
        assert data["nextSession"]["id"] == "s-new"
