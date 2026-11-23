"""SCRUM-143: the admin's reschedule-request screen is backed by these endpoints.

Covers what the screen reads and writes: the filtered list with its filing
time, approving with a new slot (bad input, conflict), refusing with an
optional note, the nav badge count, and that both people hear every decision.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import notification_events as events
from app.services.notification_events import NotificationType

from .conftest import MOCK_PATIENT, MOCK_SESSION, MOCK_THERAPIST_PROFILE
from .test_notification_events import (
    PATIENT_USER_ID,
    THERAPIST_USER_ID,
    by_type,
    recipients,
)
from .test_notification_copy_snapshot import _lookup_user
from .test_sessions import _confirmed_session, _pending_session

BASE = "/api/v1/admin/sessions"
FILED_AT = datetime(2099, 6, 30, 8, 15, tzinfo=timezone.utc)


def _filed(status="RESCHEDULE_REQUESTED", **overrides):
    row = vars(_pending_session(status)).copy()
    row.update({"updatedAt": FILED_AT, **overrides})
    return SimpleNamespace(**row)


class TestListPendingRequests:
    def test_each_row_carries_when_it_was_filed(self, admin_client, mock_db):
        mock_db.session.find_many.return_value = [_filed()]

        body = admin_client.get(f"{BASE}/pending-requests").json()

        assert body["items"][0]["requestedAt"] == FILED_AT.isoformat()

    def test_a_row_without_a_write_time_gets_an_empty_string(self, admin_client, mock_db):
        mock_db.session.find_many.return_value = [_filed(updatedAt=None)]

        body = admin_client.get(f"{BASE}/pending-requests").json()

        assert body["items"][0]["requestedAt"] == ""

    def test_no_filter_asks_for_both_kinds(self, admin_client, mock_db):
        mock_db.session.find_many.return_value = []

        admin_client.get(f"{BASE}/pending-requests")

        where = mock_db.session.find_many.await_args.kwargs["where"]
        assert where == {"status": {"in": ["RESCHEDULE_REQUESTED", "DECLINE_REQUESTED"]}}

    @pytest.mark.parametrize("kind", ["RESCHEDULE_REQUESTED", "DECLINE_REQUESTED"])
    def test_the_filter_narrows_to_one_kind(self, admin_client, mock_db, kind):
        mock_db.session.find_many.return_value = [_filed(kind)]

        body = admin_client.get(f"{BASE}/pending-requests", params={"requestType": kind}).json()

        where = mock_db.session.find_many.await_args.kwargs["where"]
        assert where == {"status": {"in": [kind]}}
        assert body["total"] == 1

    def test_an_unknown_kind_is_refused(self, admin_client, mock_db):
        response = admin_client.get(
            f"{BASE}/pending-requests", params={"requestType": "SCHEDULED"}
        )

        assert response.status_code == 400
        mock_db.session.find_many.assert_not_awaited()


class TestResolveWithNewSlot:
    def _setup(self, mock_db, session):
        mock_db.session.find_unique.return_value = session
        mock_db.session.find_first.return_value = None
        mock_db.setting.find_unique.return_value = None
        mock_db.session.update.return_value = _confirmed_session()

    @pytest.mark.parametrize(
        "slot",
        [
            {"newDate": "02/07/2099", "newTime": "11:00"},
            {"newDate": "2099-07-02", "newTime": "eleven"},
            {"newDate": "2099-13-45", "newTime": "11:00"},
        ],
    )
    def test_an_unreadable_slot_is_a_400_not_a_crash(self, admin_client, mock_db, slot):
        self._setup(mock_db, _pending_session("RESCHEDULE_REQUESTED"))

        response = admin_client.post(
            f"{BASE}/session-1/resolve-request", json={"action": "approve", **slot}
        )

        assert response.status_code == 400
        assert "YYYY-MM-DD" in response.json()["detail"]
        mock_db.session.update.assert_not_awaited()

    def test_a_taken_slot_is_a_409_with_a_readable_message(self, admin_client, mock_db):
        self._setup(mock_db, _pending_session("RESCHEDULE_REQUESTED"))
        mock_db.session.find_first.return_value = _confirmed_session()

        response = admin_client.post(
            f"{BASE}/session-1/resolve-request",
            json={"action": "approve", "newDate": "2099-07-02", "newTime": "11:00"},
        )

        assert response.status_code == 409
        assert "already booked" in response.json()["detail"]

    def test_approving_logs_the_new_slot(self, admin_client, mock_db):
        self._setup(mock_db, _pending_session("RESCHEDULE_REQUESTED"))

        admin_client.post(
            f"{BASE}/session-1/resolve-request",
            json={"action": "approve", "newDate": "2099-07-02", "newTime": "11:00"},
        )

        entry = mock_db.activitylog.create.await_args.kwargs["data"]
        assert entry["action"] == "RESOLVE_SESSION_REQUEST"
        assert entry["targetId"] == "session-1"
        assert entry["metadata"].data == {
            "requestType": "RESCHEDULE_REQUESTED",
            "action": "approve",
            "newDate": "2099-07-02",
            "newTime": "11:00",
        }


class TestRefusingARequest:
    def _setup(self, mock_db, status="RESCHEDULE_REQUESTED"):
        mock_db.session.find_unique.return_value = _pending_session(status)
        mock_db.session.update.return_value = _confirmed_session()

    def test_a_refusal_leaves_the_booking_scheduled_and_unmoved(self, admin_client, mock_db):
        self._setup(mock_db)

        response = admin_client.post(
            f"{BASE}/session-1/resolve-request",
            json={"action": "decline", "note": "That day is fully booked"},
        )

        assert response.status_code == 200
        assert mock_db.session.update.await_args.kwargs["data"] == {"status": "SCHEDULED"}

    def test_the_note_is_logged_trimmed(self, admin_client, mock_db):
        self._setup(mock_db)

        admin_client.post(
            f"{BASE}/session-1/resolve-request",
            json={"action": "decline", "note": "  Keep the original time  "},
        )

        metadata = mock_db.activitylog.create.await_args.kwargs["data"]["metadata"].data
        assert metadata["note"] == "Keep the original time"

    def test_the_note_is_optional(self, admin_client, mock_db):
        self._setup(mock_db)

        response = admin_client.post(
            f"{BASE}/session-1/resolve-request", json={"action": "decline"}
        )

        assert response.status_code == 200
        metadata = mock_db.activitylog.create.await_args.kwargs["data"]["metadata"].data
        assert "note" not in metadata

    def test_an_overlong_note_is_refused(self, admin_client, mock_db):
        self._setup(mock_db)

        response = admin_client.post(
            f"{BASE}/session-1/resolve-request",
            json={"action": "decline", "note": "x" * 501},
        )

        assert response.status_code == 422
        mock_db.session.update.assert_not_awaited()

    def test_the_decision_is_announced_with_the_note(self, admin_client, mock_db, monkeypatch):
        self._setup(mock_db)
        announce = AsyncMock()
        monkeypatch.setattr("app.routers.admin.notify_request_resolved", announce)

        admin_client.post(
            f"{BASE}/session-1/resolve-request",
            json={"action": "decline", "note": "Not possible"},
        )

        announce.assert_awaited_once()
        kwargs = announce.await_args.kwargs
        assert kwargs == {
            "request_type": "RESCHEDULE_REQUESTED",
            "approved": False,
            "note": "Not possible",
        }

    def test_an_approval_never_forwards_a_note(self, admin_client, mock_db, monkeypatch):
        self._setup(mock_db, "DECLINE_REQUESTED")
        announce = AsyncMock()
        monkeypatch.setattr("app.routers.admin.notify_request_resolved", announce)

        admin_client.post(
            f"{BASE}/session-1/resolve-request",
            json={"action": "approve", "note": "ignored"},
        )

        assert announce.await_args.kwargs["note"] == ""


SESSION_WITH_PARTIES = SimpleNamespace(
    **{
        **vars(MOCK_SESSION),
        "date": datetime(2099, 7, 2),
        "time": "11:00",
        "therapist": MOCK_THERAPIST_PROFILE,
        "patient": MOCK_PATIENT,
    }
)


def _feed_ready(mock_db):
    mock_db.session.find_unique.return_value = SESSION_WITH_PARTIES
    mock_db.notification.find_first.return_value = None
    mock_db.user.find_unique.side_effect = _lookup_user


async def _resolved(mock_db, request_type, approved, note=None):
    await events.notify_request_resolved(
        mock_db, "session-1", request_type=request_type, approved=approved, note=note
    )


class TestBothPartiesHearTheDecision:
    @pytest.mark.parametrize(
        "approved, kind",
        [
            (True, NotificationType.SESSION_RESCHEDULE_APPROVED),
            (False, NotificationType.SESSION_RESCHEDULE_DECLINED),
        ],
    )
    async def test_reschedule_decisions_reach_patient_and_therapist(
        self, mock_db, approved, kind
    ):
        _feed_ready(mock_db)

        await _resolved(mock_db, "RESCHEDULE_REQUESTED", approved)

        assert recipients(mock_db, kind) == {PATIENT_USER_ID, THERAPIST_USER_ID}

    async def test_an_approved_decline_request_tells_both_it_is_cancelled(self, mock_db):
        _feed_ready(mock_db)

        await _resolved(mock_db, "DECLINE_REQUESTED", True)

        assert recipients(mock_db, NotificationType.SESSION_DECLINE_APPROVED) == {
            PATIENT_USER_ID,
            THERAPIST_USER_ID,
        }

    async def test_a_refused_decline_request_tells_only_the_therapist(self, mock_db):
        _feed_ready(mock_db)

        await _resolved(mock_db, "DECLINE_REQUESTED", False)

        assert recipients(mock_db, NotificationType.SESSION_DECLINE_DECLINED) == {
            THERAPIST_USER_ID
        }

    async def test_a_second_decision_on_the_same_visit_is_announced_again(self, mock_db):
        # The therapist can ask again after a first decision; notify_once would
        # have swallowed the second answer. Here an earlier row exists already.
        _feed_ready(mock_db)
        mock_db.notification.find_first.return_value = SimpleNamespace(id="earlier")

        await _resolved(mock_db, "RESCHEDULE_REQUESTED", True)

        rows = by_type(mock_db, NotificationType.SESSION_RESCHEDULE_APPROVED)
        assert len(rows) == 2

    async def test_the_therapist_sees_the_note_and_the_patient_does_not(self, mock_db):
        _feed_ready(mock_db)

        await _resolved(mock_db, "RESCHEDULE_REQUESTED", False, "That day is full")

        rows = {
            r["userId"]: r["body"]
            for r in by_type(mock_db, NotificationType.SESSION_RESCHEDULE_DECLINED)
        }
        assert rows[THERAPIST_USER_ID].endswith("Reason: That day is full")
        assert "That day is full" not in rows[PATIENT_USER_ID]

    async def test_without_a_note_the_copy_is_unchanged(self, mock_db):
        _feed_ready(mock_db)

        await _resolved(mock_db, "RESCHEDULE_REQUESTED", False)

        rows = {
            r["userId"]: r["body"]
            for r in by_type(mock_db, NotificationType.SESSION_RESCHEDULE_DECLINED)
        }
        assert rows[THERAPIST_USER_ID] == (
            "Your reschedule request was declined — the session stays at "
            "Thu, 2 Jul at 11:00."
        )

    async def test_a_note_on_a_refused_decline_request_reaches_the_therapist(self, mock_db):
        _feed_ready(mock_db)

        await _resolved(mock_db, "DECLINE_REQUESTED", False, "We have no cover")

        (row,) = by_type(mock_db, NotificationType.SESSION_DECLINE_DECLINED)
        assert row["body"].endswith("Reason: We have no cover")

    async def test_an_approval_never_carries_a_note(self, mock_db):
        _feed_ready(mock_db)

        await _resolved(mock_db, "RESCHEDULE_REQUESTED", True, "leftover")

        for row in by_type(mock_db, NotificationType.SESSION_RESCHEDULE_APPROVED):
            assert "leftover" not in row["body"]


class TestNavBadge:
    def test_the_badge_counts_both_kinds_of_pending_request(self, admin_client, mock_db):
        mock_db.scheduleblockrequest.count.return_value = 1
        mock_db.refund.count.return_value = 2
        mock_db.user.count.return_value = 3
        mock_db.session.count.return_value = 4

        body = admin_client.get("/api/v1/admin/nav-badges").json()

        assert body == {
            "pendingLeaves": 1,
            "pendingRefunds": 2,
            "pendingVerifications": 3,
            "pendingRescheduleRequests": 4,
            "pendingRateChanges": 0,
        }
        where = mock_db.session.count.await_args.kwargs["where"]
        assert where == {"status": {"in": ["RESCHEDULE_REQUESTED", "DECLINE_REQUESTED"]}}
