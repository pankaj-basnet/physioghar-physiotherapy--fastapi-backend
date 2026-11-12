"""Producers render through the template store: overrides, locale, push switch."""

from types import SimpleNamespace
from unittest.mock import patch

from app.services import notification_events as events
from app.services.notification_events import NotificationType

from .test_notification_events import (
    PATIENT_USER_ID,
    THERAPIST_USER_ID,
    by_type,
    session_feed_ready,
)

PUSH = "app.services.push.dispatch.schedule_push"


def _override(type_, audience, locale, title, body):
    return SimpleNamespace(
        type=type_,
        audience=audience,
        locale=locale,
        title=title,
        body=body,
        updatedAt=None,
    )


def _arrange(mock_db, overrides=(), disabled=(), locales=None):
    session_feed_ready(mock_db)
    mock_db.notificationtemplate.find_many.return_value = list(overrides)
    mock_db.notificationtypesetting.find_many.return_value = [
        SimpleNamespace(type=t, audience=a, pushEnabled=False) for t, a in disabled
    ]
    devices = locales or {}
    mock_db.devicetoken.find_first.side_effect = lambda **kw: (
        SimpleNamespace(locale=devices[kw["where"]["userId"]])
        if kw["where"]["userId"] in devices
        else None
    )


class TestPushFlag:
    async def test_push_false_writes_the_row_and_skips_the_push(self, mock_db):
        with patch(PUSH) as schedule:
            await events.safe_notify(
                mock_db,
                PATIENT_USER_ID,
                type=NotificationType.SESSION_BOOKED,
                title="t",
                body="b",
                push=False,
            )

        mock_db.notification.create.assert_awaited_once()
        schedule.assert_not_called()

    async def test_push_is_on_by_default(self, mock_db):
        with patch(PUSH) as schedule:
            await events.safe_notify(
                mock_db,
                PATIENT_USER_ID,
                type=NotificationType.SESSION_BOOKED,
                title="t",
                body="b",
            )

        schedule.assert_called_once()

    async def test_notify_once_passes_the_flag_on(self, mock_db):
        mock_db.notification.find_first.return_value = None

        with patch(PUSH) as schedule:
            await events.notify_once(
                mock_db,
                PATIENT_USER_ID,
                type=NotificationType.SESSION_BOOKED,
                title="t",
                body="b",
                ref_id="session-1",
                push=False,
            )

        mock_db.notification.create.assert_awaited_once()
        schedule.assert_not_called()


class TestProducersUseTemplates:
    async def test_an_override_changes_the_feed_row(self, mock_db):
        _arrange(
            mock_db,
            [
                _override(
                    "SESSION_BOOKED",
                    "PATIENT",
                    "en",
                    "All set",
                    "{therapist_name} {verb} on {when}. See you!",
                )
            ],
        )

        await events.notify_session_booked(mock_db, "session-1")

        row = by_type(mock_db, NotificationType.SESSION_BOOKED)[0]
        assert row["title"] == "All set"
        assert row["body"].endswith("on Sat, 15 Jun at 09:00. See you!")
        # The therapist's template was not touched.
        assert by_type(mock_db, NotificationType.SESSION_NEW_BOOKING)[0]["title"] == "New booking"

    async def test_each_recipient_gets_their_own_locale(self, mock_db):
        _arrange(
            mock_db,
            [
                _override("SESSION_BOOKED", "PATIENT", "ne", "बुकिङ पक्का", "{when}"),
                _override("SESSION_NEW_BOOKING", "THERAPIST", "ne", "नयाँ बुकिङ", "{when}"),
            ],
            locales={PATIENT_USER_ID: "ne"},
        )

        await events.notify_session_booked(mock_db, "session-1")

        assert by_type(mock_db, NotificationType.SESSION_BOOKED)[0]["title"] == "बुकिङ पक्का"
        # The therapist's device is English, so the Nepali override is skipped.
        assert by_type(mock_db, NotificationType.SESSION_NEW_BOOKING)[0]["title"] == "New booking"

    async def test_a_disabled_push_still_writes_the_feed_row(self, mock_db):
        _arrange(mock_db, disabled=[("SESSION_BOOKED", "PATIENT")])

        with patch(PUSH) as schedule:
            await events.notify_session_booked(mock_db, "session-1")

        assert by_type(mock_db, NotificationType.SESSION_BOOKED)
        assert by_type(mock_db, NotificationType.SESSION_NEW_BOOKING)
        # Only the therapist's row (switch still on) is pushed.
        assert schedule.call_count == 1

    async def test_the_role_lookup_picks_the_template_for_shared_events(self, mock_db):
        _arrange(
            mock_db,
            [
                _override("POINTS_MATURED", "THERAPIST", "en", "Therapist points", "b"),
                _override("POINTS_MATURED", "PATIENT", "en", "Patient points", "b"),
            ],
        )
        mock_db.user.find_unique.return_value = SimpleNamespace(
            id=THERAPIST_USER_ID, role="THERAPIST"
        )

        await events.notify_points_matured(mock_db, THERAPIST_USER_ID, 500)

        assert by_type(mock_db, NotificationType.POINTS_MATURED)[0]["title"] == "Therapist points"

    async def test_a_broken_template_read_still_sends_the_default_copy(self, mock_db):
        _arrange(mock_db)
        mock_db.notificationtemplate.find_many.side_effect = RuntimeError("db down")

        await events.notify_session_booked(mock_db, "session-1")

        assert by_type(mock_db, NotificationType.SESSION_BOOKED)[0]["title"] == "Booking confirmed"

    async def test_a_failing_render_never_raises(self, mock_db):
        _arrange(mock_db)

        with patch(
            "app.services.notification_template_store.render_notification",
            side_effect=RuntimeError("boom"),
        ):
            await events.notify_session_booked(mock_db, "session-1")

        mock_db.notification.create.assert_not_awaited()
