"""SCRUM-130 notifications: the confirm request, the confirmation, the registry.

The reminder that goes to a therapist is covered with the rest of the reminder
pass in `test_completion_reminders.py`.
"""

from datetime import timedelta
from types import SimpleNamespace

import pytest

from app.services import notification_events as events
from app.services.notification_events import (
    CATEGORY_BY_TYPE,
    Audience,
    NotificationCategory,
    NotificationType,
    RefType,
)
from app.services.notification_templates import DEFAULT_TEMPLATES

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_PROFILE
from .test_notification_events import (
    PATIENT_USER_ID,
    THERAPIST_USER_ID,
    by_type,
    ended_visit,
    recipients,
)

NEW_TYPES = (
    NotificationType.SESSION_CONFIRM_REQUEST,
    NotificationType.SESSION_CONFIRMED,
    NotificationType.SESSION_COMPLETE_REMINDER,
)


def _arrange(mock_db, session=None, review=None):
    mock_db.session.find_unique.return_value = session or ended_visit()
    mock_db.notification.find_first.return_value = None
    mock_db.review.find_first.return_value = review
    mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE


class TestRegistry:
    def test_the_keys_are_their_own_names(self):
        for member in NEW_TYPES:
            assert member.value == member.name

    @pytest.mark.parametrize(
        ("type_", "category"),
        [
            (NotificationType.SESSION_CONFIRM_REQUEST, NotificationCategory.BOOKINGS),
            (NotificationType.SESSION_CONFIRMED, NotificationCategory.BOOKINGS),
            (NotificationType.SESSION_COMPLETE_REMINDER, NotificationCategory.REMINDERS),
        ],
    )
    def test_each_has_its_category(self, type_, category):
        assert CATEGORY_BY_TYPE[type_] is category

    @pytest.mark.parametrize(
        ("type_", "audience"),
        [
            (NotificationType.SESSION_CONFIRM_REQUEST, Audience.PATIENT),
            (NotificationType.SESSION_CONFIRMED, Audience.THERAPIST),
            (NotificationType.SESSION_COMPLETE_REMINDER, Audience.THERAPIST),
        ],
    )
    def test_each_has_default_copy_for_its_one_audience(self, type_, audience):
        definition = DEFAULT_TEMPLATES[(type_, audience)]
        assert definition.title and definition.body
        other = Audience.THERAPIST if audience is Audience.PATIENT else Audience.PATIENT
        assert (type_, other) not in DEFAULT_TEMPLATES
        assert definition.push_default is True


class TestConfirmRequest:
    async def test_a_completed_visit_asks_the_patient_to_confirm(self, mock_db):
        _arrange(mock_db)

        await events.notify_session_completed(mock_db, "session-1")

        rows = by_type(mock_db, NotificationType.SESSION_CONFIRM_REQUEST)
        assert [r["userId"] for r in rows] == [PATIENT_USER_ID]
        assert rows[0]["refType"] == str(RefType.SESSION)
        assert rows[0]["refId"] == "session-1"
        assert rows[0]["title"] == "Did your visit happen?"
        assert rows[0]["body"] == "Did your visit with Dr. Therapist happen? Tap to confirm."

    async def test_it_is_asked_even_when_the_visit_cannot_be_rated(self, mock_db):
        _arrange(
            mock_db,
            ended_visit(ended_ago=timedelta(days=30)),
            review=SimpleNamespace(id="review-1"),
        )

        await events.notify_session_completed(mock_db, "session-1")

        assert recipients(mock_db, NotificationType.SESSION_CONFIRM_REQUEST) == {
            PATIENT_USER_ID
        }

    async def test_it_is_written_after_the_rating_prompt_so_it_sits_on_top(self, mock_db):
        _arrange(mock_db)

        await events.notify_session_completed(mock_db, "session-1")

        patient_rows = [
            r["type"] for r in by_type_all(mock_db) if r["userId"] == PATIENT_USER_ID
        ]
        assert patient_rows == ["SESSION_RATE_REQUEST", "SESSION_CONFIRM_REQUEST"]

    async def test_it_goes_out_once_per_visit(self, mock_db):
        _arrange(mock_db)
        mock_db.notification.find_first.return_value = SimpleNamespace(id="n-1")

        await events.notify_session_completed(mock_db, "session-1")

        assert by_type(mock_db, NotificationType.SESSION_CONFIRM_REQUEST) == []

    async def test_a_dead_feed_does_not_fail_the_completion(self, mock_db):
        _arrange(mock_db)
        mock_db.notification.create.side_effect = RuntimeError("feed is down")

        await events.notify_session_completed(mock_db, "session-1")


class TestConfirmed:
    async def test_only_the_therapist_hears_it(self, mock_db):
        _arrange(mock_db)

        await events.notify_session_confirmed(mock_db, "session-1")

        rows = by_type(mock_db, NotificationType.SESSION_CONFIRMED)
        assert [r["userId"] for r in rows] == [THERAPIST_USER_ID]
        assert len(by_type_all(mock_db)) == 1
        assert rows[0]["refType"] == str(RefType.SESSION)
        assert rows[0]["refId"] == "session-1"

    async def test_the_copy_names_the_patient_and_the_release(self, mock_db):
        _arrange(mock_db)

        await events.notify_session_confirmed(mock_db, "session-1")

        row = by_type(mock_db, NotificationType.SESSION_CONFIRMED)[0]
        assert row["title"] == "Visit confirmed"
        assert row["body"] == (
            f"{MOCK_PATIENT.name} confirmed your visit. Your payment is released."
        )

    async def test_a_second_call_is_swallowed(self, mock_db):
        _arrange(mock_db)
        mock_db.notification.find_first.return_value = SimpleNamespace(id="n-1")

        await events.notify_session_confirmed(mock_db, "session-1")

        assert by_type_all(mock_db) == []

    async def test_a_missing_session_is_a_no_op(self, mock_db):
        mock_db.session.find_unique.return_value = None

        await events.notify_session_confirmed(mock_db, "session-1")

        assert by_type_all(mock_db) == []


class TestResetDropsThem:
    async def test_a_reset_visit_loses_its_confirm_request_and_confirmation(self, mock_db):
        from app.services.user_notification import delete_session_notifications

        await delete_session_notifications(mock_db, "session-1")

        types = mock_db.notification.delete_many.await_args.kwargs["where"]["type"]["in"]
        assert NotificationType.SESSION_CONFIRM_REQUEST in types
        assert NotificationType.SESSION_CONFIRMED in types


def by_type_all(mock_db):
    return [c.kwargs["data"] for c in mock_db.notification.create.call_args_list]
