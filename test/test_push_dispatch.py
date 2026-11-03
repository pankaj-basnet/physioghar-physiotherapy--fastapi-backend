"""The push hook on the notification funnel: category map, payload, dispatch."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.services.notification_events import (
    CATEGORY_BY_TYPE,
    NotificationCategory,
    NotificationType,
    notify_once,
    safe_notify,
)
from app.services.push import dispatch
from app.services.push.base import PushProvider, PushResult
from app.services.push.dispatch import (
    build_message,
    push_notification,
    drain_pending,
    schedule_push,
)

from .conftest import MOCK_ADMIN, MOCK_PATIENT, MOCK_THERAPIST_USER, NOW

TOKEN_A = "token-a-" + "a" * 40
TOKEN_B = "token-b-" + "b" * 40


def _notification(**overrides):
    fields = {
        "id": "notification-1",
        "userId": "patient-1",
        "type": "SESSION_BOOKED",
        "title": "Booking confirmed",
        "body": "Anita will visit you on Sat, 14 Jun at 10:00.",
        "refType": "SESSION",
        "refId": "session-1",
    }
    return SimpleNamespace(**{**fields, **overrides})


def _device(token, device_id=None):
    return SimpleNamespace(id=device_id or f"device-{token[:7]}", token=token)


class FakeProvider(PushProvider):
    def __init__(self, results=None, error=None, delay=0.0):
        self.sent = []
        self.results = results or {}
        self.error = error
        self.delay = delay

    async def send(self, token, message):
        self.sent.append((token, message))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.results.get(token, PushResult.ok())


@pytest.fixture
def provider(monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(dispatch, "get_push_provider", lambda: fake)
    return fake


def _recipient(mock_db, user, devices):
    mock_db.user.find_unique.return_value = user
    mock_db.devicetoken.find_many.return_value = devices


class TestCategoryMap:
    def test_every_notification_type_has_a_category(self):
        assert set(CATEGORY_BY_TYPE) == set(NotificationType)

    def test_categories_follow_the_contract(self):
        expected = {
            NotificationType.SESSION_BOOKED: NotificationCategory.BOOKINGS,
            NotificationType.SESSION_RATE_REQUEST: NotificationCategory.BOOKINGS,
            NotificationType.PAYMENT_RECEIVED: NotificationCategory.PAYMENTS,
            NotificationType.REFUND_DENIED: NotificationCategory.PAYMENTS,
            NotificationType.REPORT_UPLOADED: NotificationCategory.ACCOUNT,
            NotificationType.LEAVE_REJECTED: NotificationCategory.ACCOUNT,
            NotificationType.POINTS_MATURED: NotificationCategory.REWARDS,
        }
        for notification_type, category in expected.items():
            assert CATEGORY_BY_TYPE[notification_type] is category

    def test_the_category_set_matches_the_contract(self):
        assert set(NotificationCategory) == {
            "BOOKINGS",
            "PAYMENTS",
            "ACCOUNT",
            "REWARDS",
            "REMINDERS",
        }


class TestBuildMessage:
    def test_payload_matches_the_contract(self):
        message = build_message(_notification())

        assert message.title == "Booking confirmed"
        assert message.body.startswith("Anita")
        assert message.channel_id == "bookings"
        assert message.data == {
            "notificationId": "notification-1",
            "type": "SESSION_BOOKED",
            "refType": "SESSION",
            "refId": "session-1",
            "category": "BOOKINGS",
        }

    def test_missing_refs_become_empty_strings_and_every_value_is_a_string(self):
        message = build_message(_notification(refType=None, refId=None))

        assert message.data["refType"] == ""
        assert message.data["refId"] == ""
        assert all(isinstance(v, str) for v in message.data.values())

    @pytest.mark.parametrize(
        ("type_", "channel"),
        [
            ("PAYMENT_RECEIVED", "payments"),
            ("APPLICATION_APPROVED", "account"),
            ("REFERRAL_REWARDED", "rewards"),
        ],
    )
    def test_channel_id_follows_the_category(self, type_, channel):
        message = build_message(_notification(type=type_))

        assert message.channel_id == channel
        assert message.data["category"] == channel.upper()

    def test_an_unregistered_type_is_pushed_as_account(self):
        message = build_message(_notification(type="ADMIN_ANNOUNCEMENT"))

        assert message.channel_id == "account"
        assert message.data["type"] == "ADMIN_ANNOUNCEMENT"
        assert message.data["category"] == "ACCOUNT"


class TestPushNotification:
    async def test_sends_to_every_device_of_the_recipient(self, mock_db, provider):
        _recipient(mock_db, MOCK_PATIENT, [_device(TOKEN_A), _device(TOKEN_B)])

        await push_notification(mock_db, _notification())

        assert sorted(token for token, _ in provider.sent) == [TOKEN_A, TOKEN_B]
        mock_db.devicetoken.find_many.assert_awaited_once_with(
            where={"userId": MOCK_PATIENT.id}, order={"lastSeenAt": "desc"}
        )

    @pytest.mark.parametrize("user", [MOCK_PATIENT, MOCK_THERAPIST_USER])
    async def test_patients_and_therapists_are_pushed(self, mock_db, provider, user):
        _recipient(mock_db, user, [_device(TOKEN_A)])

        await push_notification(mock_db, _notification(userId=user.id))

        assert len(provider.sent) == 1

    async def test_admins_are_never_pushed(self, mock_db, provider):
        _recipient(mock_db, MOCK_ADMIN, [_device(TOKEN_A)])

        await push_notification(mock_db, _notification(userId=MOCK_ADMIN.id))

        assert provider.sent == []
        mock_db.devicetoken.find_many.assert_not_awaited()

    async def test_an_unknown_recipient_is_skipped(self, mock_db, provider):
        _recipient(mock_db, None, [_device(TOKEN_A)])

        await push_notification(mock_db, _notification())

        assert provider.sent == []

    async def test_a_recipient_without_devices_does_not_need_a_provider(
        self, mock_db, monkeypatch
    ):
        _recipient(mock_db, MOCK_PATIENT, [])
        get_provider = MagicMock()
        monkeypatch.setattr(dispatch, "get_push_provider", get_provider)

        await push_notification(mock_db, _notification())

        get_provider.assert_not_called()

    async def test_fan_out_concurrency_is_bounded(self, mock_db, monkeypatch):
        class CountingProvider(PushProvider):
            def __init__(self):
                self.active = 0
                self.peak = 0

            async def send(self, token, message):
                self.active += 1
                self.peak = max(self.peak, self.active)
                await asyncio.sleep(0.01)
                self.active -= 1
                return PushResult.ok()

        counting = CountingProvider()
        monkeypatch.setattr(dispatch, "get_push_provider", lambda: counting)
        devices = [_device(f"token-{i:02d}-" + "x" * 40) for i in range(30)]
        _recipient(mock_db, MOCK_PATIENT, devices)

        await push_notification(mock_db, _notification())

        assert dispatch.MAX_CONCURRENT_SENDS == 10
        assert counting.peak == 10

    async def test_a_dead_token_is_deleted(self, mock_db, provider):
        provider.results = {TOKEN_A: PushResult.invalid_token("UNREGISTERED")}
        _recipient(
            mock_db,
            MOCK_PATIENT,
            [_device(TOKEN_A, "device-a"), _device(TOKEN_B, "device-b")],
        )

        await push_notification(mock_db, _notification())

        mock_db.devicetoken.delete_many.assert_awaited_once_with(
            where={"id": "device-a"}
        )
        assert len(provider.sent) == 2

    async def test_a_transient_error_keeps_the_token(self, mock_db, provider):
        provider.results = {TOKEN_A: PushResult.error("UnavailableError")}
        _recipient(mock_db, MOCK_PATIENT, [_device(TOKEN_A)])

        await push_notification(mock_db, _notification())

        mock_db.devicetoken.delete_many.assert_not_awaited()

    async def test_a_provider_exception_is_swallowed_and_keeps_the_token(
        self, mock_db, provider, caplog
    ):
        provider.error = RuntimeError("boom")
        _recipient(mock_db, MOCK_PATIENT, [_device(TOKEN_A)])

        with caplog.at_level(logging.ERROR):
            await push_notification(mock_db, _notification())

        mock_db.devicetoken.delete_many.assert_not_awaited()
        assert TOKEN_A not in caplog.text

    async def test_one_failing_device_does_not_stop_the_others(
        self, mock_db, monkeypatch
    ):
        class FailsOnA(FakeProvider):
            async def send(self, token, message):
                await super().send(token, message)
                if token == TOKEN_A:
                    raise RuntimeError("boom")
                return PushResult.ok()

        failing = FailsOnA()
        monkeypatch.setattr(dispatch, "get_push_provider", lambda: failing)
        _recipient(mock_db, MOCK_PATIENT, [_device(TOKEN_A), _device(TOKEN_B)])

        await push_notification(mock_db, _notification())

        assert len(failing.sent) == 2

    async def test_a_slow_provider_is_timed_out(self, mock_db, provider, monkeypatch):
        monkeypatch.setattr(dispatch, "PUSH_TIMEOUT_SECONDS", 0.01)
        provider.delay = 1.0
        _recipient(mock_db, MOCK_PATIENT, [_device(TOKEN_A)])

        await asyncio.wait_for(push_notification(mock_db, _notification()), 0.5)

        mock_db.devicetoken.delete_many.assert_not_awaited()

    async def test_database_errors_never_raise(self, mock_db, provider):
        mock_db.user.find_unique.side_effect = RuntimeError("db down")

        await push_notification(mock_db, _notification())

        assert provider.sent == []

    async def test_a_db_that_returns_non_awaitables_never_raises(self, provider):
        await push_notification(MagicMock(), _notification())

        assert provider.sent == []


class TestSchedulePush:
    async def test_runs_in_the_background_and_releases_its_reference(
        self, mock_db, provider
    ):
        _recipient(mock_db, MOCK_PATIENT, [_device(TOKEN_A)])

        schedule_push(mock_db, _notification())

        assert provider.sent == []
        assert len(dispatch._pending) == 1
        await asyncio.gather(*dispatch._pending)
        await asyncio.sleep(0)
        assert len(provider.sent) == 1
        assert dispatch._pending == set()

    async def test_nothing_is_scheduled_without_a_notification(self, mock_db):
        schedule_push(mock_db, None)

        assert dispatch._pending == set()

    def test_without_a_running_loop_it_logs_and_does_not_raise(self, mock_db):
        schedule_push(mock_db, _notification())

        assert dispatch._pending == set()


class TestDrainPending:
    async def test_waits_for_in_flight_pushes(self, mock_db, provider):
        provider.delay = 0.05
        _recipient(mock_db, MOCK_PATIENT, [_device(TOKEN_A)])
        schedule_push(mock_db, _notification())

        await drain_pending()

        assert len(provider.sent) == 1
        assert dispatch._pending == set()

    async def test_cancels_what_is_still_running_after_the_timeout(
        self, mock_db, provider
    ):
        provider.delay = 5.0
        _recipient(mock_db, MOCK_PATIENT, [_device(TOKEN_A)])
        schedule_push(mock_db, _notification())
        task = next(iter(dispatch._pending))

        await asyncio.wait_for(drain_pending(timeout=0.05), 1.0)

        assert task.cancelled()
        assert dispatch._pending == set()

    async def test_returns_at_once_when_nothing_is_pending(self):
        await asyncio.wait_for(drain_pending(), 0.5)


class TestFunnelHook:
    async def test_safe_notify_schedules_a_push_for_the_created_row(self, mock_db):
        created = _notification()
        mock_db.notification.create.return_value = created

        with patch("app.services.push.dispatch.schedule_push") as schedule:
            await safe_notify(
                mock_db,
                "patient-1",
                type=NotificationType.SESSION_BOOKED,
                title="t",
                body="b",
            )

        schedule.assert_called_once_with(mock_db, created)

    async def test_notify_once_pushes_through_the_same_funnel(self, mock_db):
        mock_db.notification.find_first.return_value = None
        mock_db.notification.create.return_value = _notification()

        with patch("app.services.push.dispatch.schedule_push") as schedule:
            await notify_once(
                mock_db,
                "patient-1",
                type=NotificationType.SESSION_BOOKED,
                title="t",
                body="b",
                ref_id="session-1",
            )

        schedule.assert_called_once()

    async def test_a_deduped_notification_is_not_pushed_again(self, mock_db):
        mock_db.notification.find_first.return_value = _notification()

        with patch("app.services.push.dispatch.schedule_push") as schedule:
            await notify_once(
                mock_db,
                "patient-1",
                type=NotificationType.SESSION_BOOKED,
                title="t",
                body="b",
                ref_id="session-1",
            )

        schedule.assert_not_called()

    async def test_no_push_when_the_feed_write_fails(self, mock_db):
        mock_db.notification.create.side_effect = RuntimeError("db down")

        with patch("app.services.push.dispatch.schedule_push") as schedule:
            await safe_notify(mock_db, "patient-1", type="X", title="t", body="b")

        schedule.assert_not_called()

    async def test_safe_notify_returns_when_push_scheduling_fails(self, mock_db):
        mock_db.notification.create.return_value = _notification()

        with patch(
            "app.services.push.dispatch.schedule_push", side_effect=RuntimeError("x")
        ):
            await safe_notify(mock_db, "patient-1", type="X", title="t", body="b")

        mock_db.notification.create.assert_awaited_once()

    async def test_the_hook_sends_nothing_with_the_null_provider(self, mock_db):
        mock_db.notification.create.return_value = _notification()
        _recipient(mock_db, MOCK_PATIENT, [_device(TOKEN_A)])

        await safe_notify(mock_db, "patient-1", type="X", title="t", body="b")
        await asyncio.gather(*dispatch._pending)

        mock_db.devicetoken.delete_many.assert_not_awaited()


class TestAdminCreateRoute:
    def test_the_admin_route_triggers_a_push_for_the_created_row(
        self, admin_client, mock_db
    ):
        created = SimpleNamespace(
            **{**vars(_notification()), "readAt": None, "createdAt": NOW}
        )
        mock_db.notification.create.return_value = created

        with patch("app.routers.notifications.schedule_push") as schedule:
            response = admin_client.post(
                "/api/v1/notifications",
                json={"userId": "patient-1", "type": "TEST", "title": "t", "body": "b"},
            )

        assert response.status_code == 201
        schedule.assert_called_once_with(mock_db, created)
