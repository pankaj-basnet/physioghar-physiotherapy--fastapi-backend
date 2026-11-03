"""Copy resolution, the override cache, and the admin write helpers."""

from datetime import datetime
from types import SimpleNamespace

import pytest

from app.services import notification_template_store as store
from app.services.notification_events import NotificationType
from app.services.notification_templates import DEFAULT_TEMPLATES, Audience

BOOKED = DEFAULT_TEMPLATES[(NotificationType.SESSION_BOOKED, Audience.PATIENT)]
VALUES = {"therapist_name": "Anita", "verb": "will see you", "when": "Sat at 10:00"}
UPDATED = datetime(2026, 11, 3, 10, 0, 0)


def _override(locale, title, body, type_="SESSION_BOOKED", audience="PATIENT"):
    return SimpleNamespace(
        type=type_,
        audience=audience,
        locale=locale,
        title=title,
        body=body,
        updatedAt=UPDATED,
    )


def _setting(enabled, type_="SESSION_BOOKED", audience="PATIENT"):
    return SimpleNamespace(type=type_, audience=audience, pushEnabled=enabled)


def _device(mock_db, locale):
    mock_db.devicetoken.find_first.return_value = (
        SimpleNamespace(locale=locale) if locale else None
    )


async def render(mock_db):
    return await store.render_notification(
        mock_db, NotificationType.SESSION_BOOKED, Audience.PATIENT, VALUES, "patient-1"
    )


class TestResolutionOrder:
    async def test_the_code_default_is_used_when_nothing_is_overridden(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []

        rendered = await render(mock_db)

        assert rendered.title == "Booking confirmed"
        assert rendered.body == "Anita will see you on Sat at 10:00."
        assert rendered.push_enabled is True

    async def test_an_english_override_beats_the_default(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = [
            _override("en", "Booked!", "{therapist_name} is booked for {when}.")
        ]
        mock_db.notificationtypesetting.find_many.return_value = []

        rendered = await render(mock_db)

        assert (rendered.title, rendered.body) == ("Booked!", "Anita is booked for Sat at 10:00.")

    async def test_a_nepali_override_beats_the_english_one(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = [
            _override("en", "Booked!", "english"),
            _override("ne", "बुक भयो", "{therapist_name} {when}"),
        ]
        mock_db.notificationtypesetting.find_many.return_value = []
        _device(mock_db, "ne")

        rendered = await render(mock_db)

        assert (rendered.title, rendered.body) == ("बुक भयो", "Anita Sat at 10:00")

    async def test_nepali_falls_back_to_the_english_override_then_the_default(
        self, mock_db
    ):
        _device(mock_db, "ne")
        mock_db.notificationtypesetting.find_many.return_value = []

        mock_db.notificationtemplate.find_many.return_value = [
            _override("en", "Booked!", "english")
        ]
        assert (await render(mock_db)).title == "Booked!"

        store.invalidate_cache()
        mock_db.notificationtemplate.find_many.return_value = []
        assert (await render(mock_db)).title == "Booking confirmed"

    async def test_an_override_for_another_type_is_ignored(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = [
            _override("en", "x", "y", audience="THERAPIST"),
            _override("en", "x", "y", type_="SESSION_STARTED"),
        ]
        mock_db.notificationtypesetting.find_many.return_value = []

        assert (await render(mock_db)).title == "Booking confirmed"

    async def test_a_stored_placeholder_that_is_not_allowed_stays_literal(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = [
            _override("en", "t", "{therapist_name} {patient_name}")
        ]
        mock_db.notificationtypesetting.find_many.return_value = []

        assert (await render(mock_db)).body == "Anita {patient_name}"


class TestEmptyRender:
    async def _render_denied(self, mock_db, title, body, values):
        mock_db.notificationtemplate.find_many.return_value = [
            _override("en", title, body, type_="REFUND_DENIED")
        ]
        mock_db.notificationtypesetting.find_many.return_value = []
        return await store.render_notification(
            mock_db, NotificationType.REFUND_DENIED, Audience.PATIENT, values, "patient-1"
        )

    async def test_a_body_that_renders_empty_falls_back_to_the_default_body(
        self, mock_db
    ):
        values = {"amount": "Rs 1,500", "reason_note": ""}

        rendered = await self._render_denied(mock_db, "Custom title", "{reason_note}", values)

        assert rendered.title == "Custom title"
        assert rendered.body.startswith("We could not approve your refund of Rs 1,500.")

    async def test_a_title_that_renders_empty_falls_back_to_the_default_title(
        self, mock_db
    ):
        values = {"amount": "Rs 1,500", "reason_note": "  "}

        rendered = await self._render_denied(mock_db, "{reason_note}", "Custom body", values)

        assert rendered.title == "Refund not approved"
        assert rendered.body == "Custom body"

    async def test_a_value_that_is_present_keeps_the_override(self, mock_db):
        values = {"amount": "Rs 1,500", "reason_note": "Reason: Too late"}

        rendered = await self._render_denied(
            mock_db, "{reason_note}", "{reason_note}", values
        )

        assert (rendered.title, rendered.body) == ("Reason: Too late", "Reason: Too late")


class TestPushSwitch:
    async def test_a_disabled_type_reports_push_off(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = [_setting(False)]

        assert (await render(mock_db)).push_enabled is False

    async def test_the_switch_is_per_audience(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = [
            _setting(False, audience="THERAPIST")
        ]

        assert (await render(mock_db)).push_enabled is True

    async def test_an_explicit_enabled_row_leaves_push_on(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = [_setting(True)]

        assert (await render(mock_db)).push_enabled is True


class TestLocale:
    async def test_the_most_recent_device_decides(self, mock_db):
        _device(mock_db, "ne")

        assert await store.resolve_locale(mock_db, "patient-1") == "ne"
        mock_db.devicetoken.find_first.assert_awaited_once_with(
            where={"userId": "patient-1"}, order={"lastSeenAt": "desc"}
        )

    async def test_no_device_means_english(self, mock_db):
        _device(mock_db, None)

        assert await store.resolve_locale(mock_db, "patient-1") == "en"

    async def test_an_unknown_locale_means_english(self, mock_db):
        _device(mock_db, "fr")

        assert await store.resolve_locale(mock_db, "patient-1") == "en"

    async def test_a_lookup_failure_means_english(self, mock_db):
        mock_db.devicetoken.find_first.side_effect = RuntimeError("db down")

        assert await store.resolve_locale(mock_db, "patient-1") == "en"

    async def test_no_user_means_english_without_a_query(self, mock_db):
        assert await store.resolve_locale(mock_db, None) == "en"
        mock_db.devicetoken.find_first.assert_not_awaited()


class TestCache:
    async def test_the_tables_are_read_once_within_the_ttl(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []

        await render(mock_db)
        await render(mock_db)

        mock_db.notificationtemplate.find_many.assert_awaited_once()
        mock_db.notificationtypesetting.find_many.assert_awaited_once()

    async def test_an_expired_cache_is_reloaded(self, mock_db, monkeypatch):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []
        now = [100.0]
        monkeypatch.setattr(store, "time", SimpleNamespace(monotonic=lambda: now[0]))

        await store.load_overrides(mock_db)
        now[0] += store.CACHE_TTL_SECONDS + 1
        await store.load_overrides(mock_db)

        assert mock_db.notificationtemplate.find_many.await_count == 2

    async def test_invalidation_forces_a_reload(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []

        await render(mock_db)
        store.invalidate_cache()
        await render(mock_db)

        assert mock_db.notificationtemplate.find_many.await_count == 2

    async def test_a_failed_read_uses_defaults_and_is_not_cached(self, mock_db):
        mock_db.notificationtemplate.find_many.side_effect = RuntimeError("db down")
        mock_db.notificationtypesetting.find_many.return_value = []

        rendered = await render(mock_db)
        assert rendered.title == "Booking confirmed"
        assert rendered.push_enabled is True

        mock_db.notificationtemplate.find_many.side_effect = None
        mock_db.notificationtemplate.find_many.return_value = [
            _override("en", "Booked!", "b")
        ]
        assert (await render(mock_db)).title == "Booked!"


class TestWrites:
    async def test_saving_an_override_upserts_and_invalidates(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []
        await render(mock_db)

        await store.save_override(
            mock_db, BOOKED, "ne", title="t", body="b", admin_id="admin-1"
        )

        call = mock_db.notificationtemplate.upsert.await_args.kwargs
        assert call["where"] == {
            "type_audience_locale": {
                "type": "SESSION_BOOKED",
                "audience": "PATIENT",
                "locale": "ne",
            }
        }
        assert call["data"]["create"]["title"] == "t"
        assert call["data"]["update"]["updatedById"] == "admin-1"
        assert "updatedAt" in call["data"]["create"]
        assert "updatedAt" in call["data"]["update"]
        await render(mock_db)
        assert mock_db.notificationtemplate.find_many.await_count == 2

    async def test_deleting_an_override_invalidates(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []
        await render(mock_db)

        await store.delete_override(mock_db, BOOKED, "ne")

        mock_db.notificationtemplate.delete_many.assert_awaited_once_with(
            where={"type": "SESSION_BOOKED", "audience": "PATIENT", "locale": "ne"}
        )
        await render(mock_db)
        assert mock_db.notificationtemplate.find_many.await_count == 2

    async def test_the_push_switch_upserts_and_invalidates(self, mock_db):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []
        await render(mock_db)

        await store.set_push_enabled(mock_db, BOOKED, False)

        call = mock_db.notificationtypesetting.upsert.await_args.kwargs
        assert call["where"] == {
            "type_audience": {"type": "SESSION_BOOKED", "audience": "PATIENT"}
        }
        assert call["data"]["update"]["pushEnabled"] is False
        await render(mock_db)
        assert mock_db.notificationtypesetting.find_many.await_count == 2
