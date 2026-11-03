"""Admin endpoints for notification templates."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services import notification_events as events
from app.services.notification_events import NotificationType
from app.services.notification_templates import DEFAULT_TEMPLATES

from .conftest import MOCK_ADMIN
from .test_notification_events import by_type, session_feed_ready

BASE = "/api/v1/admin/notification-templates"
BOOKED = f"{BASE}/SESSION_BOOKED/PATIENT"


@pytest.fixture
def stored(mock_db):
    """A tiny in-memory stand-in for the two override tables."""
    templates: dict[tuple, SimpleNamespace] = {}
    settings: dict[tuple, SimpleNamespace] = {}

    async def upsert_template(*, where, data):
        key = where["type_audience_locale"]
        row = SimpleNamespace(**{**data["create"], **data["update"]})
        templates[(key["type"], key["audience"], key["locale"])] = row
        return row

    async def delete_templates(*, where):
        templates.pop((where["type"], where["audience"], where["locale"]), None)

    async def upsert_setting(*, where, data):
        key = where["type_audience"]
        row = SimpleNamespace(**{**data["create"], **data["update"]})
        settings[(key["type"], key["audience"])] = row
        return row

    mock_db.notificationtemplate.find_many.side_effect = lambda **kw: list(templates.values())
    mock_db.notificationtemplate.upsert.side_effect = upsert_template
    mock_db.notificationtemplate.delete_many.side_effect = delete_templates
    mock_db.notificationtypesetting.find_many.side_effect = lambda **kw: list(settings.values())
    mock_db.notificationtypesetting.upsert.side_effect = upsert_setting
    return SimpleNamespace(templates=templates, settings=settings)


def _get(admin_client, type_="SESSION_BOOKED", audience="PATIENT"):
    templates = admin_client.get(BASE).json()["templates"]
    return next(t for t in templates if t["type"] == type_ and t["audience"] == audience)


class TestList:
    def test_lists_every_default_with_the_contract_shape(self, admin_client, stored):
        response = admin_client.get(BASE)

        assert response.status_code == 200
        templates = response.json()["templates"]
        assert len(templates) == len(DEFAULT_TEMPLATES)
        booked = next(
            t for t in templates if (t["type"], t["audience"]) == ("SESSION_BOOKED", "PATIENT")
        )
        assert booked["category"] == "BOOKINGS"
        assert booked["description"]
        assert booked["pushEnabled"] is True
        assert booked["placeholders"] == [
            {"name": "therapist_name", "example": "Anita Sharma"},
            {"name": "verb", "example": "will visit you"},
            {"name": "when", "example": "Sat, 14 Jun at 10:00"},
        ]
        assert booked["default"] == {
            "title": "Booking confirmed",
            "body": "{therapist_name} {verb} on {when}.",
        }
        assert booked["locales"] == {
            "en": {
                "title": "Booking confirmed",
                "body": "{therapist_name} {verb} on {when}.",
                "isOverride": False,
                "updatedAt": None,
            },
            "ne": None,
        }

    def test_a_database_failure_is_an_error_not_silent_defaults(
        self, admin_client, mock_db
    ):
        mock_db.notificationtemplate.find_many.side_effect = RuntimeError("db down")

        with pytest.raises(RuntimeError):
            admin_client.get(BASE)


class TestSave:
    def test_put_then_get_shows_the_override(self, admin_client, stored, mock_db):
        response = admin_client.put(
            f"{BOOKED}/en",
            json={"title": "  All set  ", "body": "{therapist_name} on {when}."},
        )

        assert response.status_code == 200
        en = response.json()["locales"]["en"]
        assert en["title"] == "All set"
        assert en["isOverride"] is True
        assert en["updatedAt"] is not None
        assert response.json()["default"]["title"] == "Booking confirmed"
        assert _get(admin_client)["locales"]["en"]["body"] == "{therapist_name} on {when}."
        assert stored.templates[("SESSION_BOOKED", "PATIENT", "en")].updatedById == "admin-1"

    def test_setting_nepali_fills_the_ne_slot_only(self, admin_client, stored):
        admin_client.put(f"{BOOKED}/ne", json={"title": "बुकिङ", "body": "{when}"})

        template = _get(admin_client)
        assert template["locales"]["ne"]["isOverride"] is True
        assert template["locales"]["en"]["isOverride"] is False

    def test_the_change_is_logged(self, admin_client, stored, mock_db):
        admin_client.put(f"{BOOKED}/en", json={"title": "t", "body": "b"})

        data = mock_db.activitylog.create.await_args.kwargs["data"]
        assert data["adminId"] == MOCK_ADMIN.id
        assert data["action"] == "UPDATE_NOTIFICATION_TEMPLATE"
        assert data["targetId"] == "SESSION_BOOKED:PATIENT:en"

    def test_the_log_records_the_new_text(self, admin_client, stored, mock_db):
        title, body = "T" * 120, "B" * 300
        admin_client.put(f"{BOOKED}/en", json={"title": title, "body": body})

        metadata = mock_db.activitylog.create.await_args.kwargs["data"]["metadata"].data
        assert metadata["name"] == "SESSION_BOOKED (PATIENT, en)"
        assert metadata["title"] == title
        assert metadata["body"] == "B" * 200

    def test_the_log_keeps_short_text_whole(self, admin_client, stored, mock_db):
        admin_client.put(f"{BOOKED}/en", json={"title": "t", "body": "b"})

        metadata = mock_db.activitylog.create.await_args.kwargs["data"]["metadata"].data
        assert (metadata["title"], metadata["body"]) == ("t", "b")

    def test_a_reset_does_not_log_text(self, admin_client, stored, mock_db):
        admin_client.delete(f"{BOOKED}/en")

        metadata = mock_db.activitylog.create.await_args.kwargs["data"]["metadata"].data
        assert set(metadata) == {"name"}

    def test_the_locales_come_from_the_supported_set(self):
        from typing import get_args

        from app.routers.admin_notification_templates import Locale
        from app.services.device_tokens import SUPPORTED_LOCALES

        assert set(get_args(Locale)) == SUPPORTED_LOCALES

    def test_an_unknown_placeholder_is_rejected_with_the_names(
        self, admin_client, stored, mock_db
    ):
        response = admin_client.put(
            f"{BOOKED}/en",
            json={"title": "{nope}", "body": "{when} {patient_name} {nope}"},
        )

        assert response.status_code == 422
        detail = response.json()["detail"]
        assert detail["unknownPlaceholders"] == ["nope", "patient_name"]
        assert "{nope}" in detail["message"]
        mock_db.notificationtemplate.upsert.assert_not_awaited()
        mock_db.activitylog.create.assert_not_awaited()

    @pytest.mark.parametrize(
        ("text", "fragment"),
        [
            ("Visit { when }", "{ when }"),
            ("Visit {when", "{when"),
            ("Visit {when }", "{when }"),
            ("Visit when}", "}"),
        ],
    )
    @pytest.mark.parametrize("field", ["title", "body"])
    def test_malformed_braces_are_rejected_with_the_fragment(
        self, admin_client, stored, mock_db, field, text, fragment
    ):
        payload = {"title": "t", "body": "b", field: text}

        response = admin_client.put(f"{BOOKED}/en", json=payload)

        assert response.status_code == 422
        detail = response.json()["detail"]
        assert fragment in detail["message"]
        assert detail["unknownPlaceholders"] == []
        mock_db.notificationtemplate.upsert.assert_not_awaited()

    def test_malformed_braces_are_rejected_in_a_preview_too(self, admin_client, stored):
        response = admin_client.post(
            f"{BOOKED}/en/preview", json={"title": "{ when }", "body": "b"}
        )

        assert response.status_code == 422

    def test_unknown_names_are_reported_before_stray_braces(self, admin_client, stored):
        response = admin_client.put(
            f"{BOOKED}/en", json={"title": "{{nope}}", "body": "b"}
        )

        assert response.json()["detail"]["unknownPlaceholders"] == ["nope"]

    @pytest.mark.parametrize(
        "payload",
        [
            {"title": "", "body": "b"},
            {"title": "   ", "body": "b"},
            {"title": "t", "body": ""},
            {"title": "x" * 121, "body": "b"},
            {"title": "t", "body": "x" * 501},
            {"title": "line\nbreak", "body": "b"},
            {"title": "t", "body": "bell\x07"},
            {"title": "t", "body": "tab\there"},
        ],
    )
    def test_invalid_text_is_rejected(self, admin_client, stored, payload):
        assert admin_client.put(f"{BOOKED}/en", json=payload).status_code == 422

    def test_the_limits_are_inclusive(self, admin_client, stored):
        response = admin_client.put(
            f"{BOOKED}/en", json={"title": "x" * 120, "body": "y" * 500}
        )

        assert response.status_code == 200

    def test_unknown_template_or_locale(self, admin_client, stored):
        body = {"title": "t", "body": "b"}
        assert admin_client.put(f"{BASE}/NOPE/PATIENT/en", json=body).status_code == 404
        # SESSION_NEW_BOOKING only exists for therapists.
        assert (
            admin_client.put(f"{BASE}/SESSION_NEW_BOOKING/PATIENT/en", json=body).status_code
            == 404
        )
        assert admin_client.put(f"{BOOKED}/fr", json=body).status_code == 422


class TestReset:
    def test_delete_resets_the_locale_to_the_default(self, admin_client, stored, mock_db):
        admin_client.put(f"{BOOKED}/en", json={"title": "t", "body": "b"})
        admin_client.put(f"{BOOKED}/ne", json={"title": "t", "body": "b"})

        assert admin_client.delete(f"{BOOKED}/en").status_code == 204
        assert admin_client.delete(f"{BOOKED}/ne").status_code == 204

        template = _get(admin_client)
        assert template["locales"]["en"]["isOverride"] is False
        assert template["locales"]["en"]["title"] == "Booking confirmed"
        assert template["locales"]["ne"] is None
        actions = [c.kwargs["data"]["action"] for c in mock_db.activitylog.create.await_args_list]
        assert actions.count("RESET_NOTIFICATION_TEMPLATE") == 2

    def test_deleting_what_is_not_there_is_fine(self, admin_client, stored):
        assert admin_client.delete(f"{BOOKED}/ne").status_code == 204

    def test_unknown_template(self, admin_client, stored):
        assert admin_client.delete(f"{BASE}/NOPE/PATIENT/en").status_code == 404


class TestPushSwitch:
    def test_patch_turns_push_off_and_on(self, admin_client, stored, mock_db):
        response = admin_client.patch(BOOKED, json={"pushEnabled": False})

        assert response.status_code == 200
        assert response.json()["pushEnabled"] is False
        assert _get(admin_client)["pushEnabled"] is False
        # The other audience of the same type is untouched.
        assert _get(admin_client, "SESSION_RESCHEDULED", "PATIENT")["pushEnabled"] is True

        assert admin_client.patch(BOOKED, json={"pushEnabled": True}).json()["pushEnabled"] is True
        data = mock_db.activitylog.create.await_args.kwargs["data"]
        assert data["action"] == "UPDATE_NOTIFICATION_PUSH"

    async def test_a_disabled_type_still_writes_the_feed_row_but_is_not_pushed(
        self, admin_client, stored, mock_db
    ):
        admin_client.patch(BOOKED, json={"pushEnabled": False})
        session_feed_ready(mock_db)
        mock_db.devicetoken.find_first.return_value = None

        with patch("app.services.push.dispatch.schedule_push") as schedule:
            await events.notify_session_booked(mock_db, "session-1")

        assert by_type(mock_db, NotificationType.SESSION_BOOKED)
        assert by_type(mock_db, NotificationType.SESSION_NEW_BOOKING)
        # Only the therapist's notification, whose switch is still on, is pushed.
        schedule.assert_called_once()

    def test_unknown_template(self, admin_client, stored):
        assert admin_client.patch(f"{BASE}/NOPE/PATIENT", json={"pushEnabled": False}).status_code == 404

    def test_a_non_boolean_is_rejected(self, admin_client, stored):
        assert admin_client.patch(BOOKED, json={"pushEnabled": "maybe"}).status_code == 422


class TestPreview:
    def test_renders_with_the_examples(self, admin_client, stored, mock_db):
        response = admin_client.post(
            f"{BOOKED}/en/preview",
            json={"title": "Hi {therapist_name}", "body": "{therapist_name} {verb} on {when}."},
        )

        assert response.status_code == 200
        assert response.json() == {
            "title": "Hi Anita Sharma",
            "body": "Anita Sharma will visit you on Sat, 14 Jun at 10:00.",
        }
        mock_db.notificationtemplate.upsert.assert_not_awaited()
        mock_db.activitylog.create.assert_not_awaited()

    def test_an_unknown_placeholder_is_rejected(self, admin_client, stored):
        response = admin_client.post(
            f"{BOOKED}/en/preview", json={"title": "{x}", "body": "b"}
        )

        assert response.status_code == 422
        assert response.json()["detail"]["unknownPlaceholders"] == ["x"]

    def test_a_default_with_empty_optional_fragments_previews_cleanly(
        self, admin_client, stored
    ):
        response = admin_client.post(
            f"{BASE}/REFUND_DENIED/PATIENT/en/preview",
            json={"title": "t", "body": "Sorry. {reason_note} Call us."},
        )

        assert response.json()["body"] == "Sorry. Reason: The session was attended Call us."


class TestAccess:
    def test_patients_are_forbidden(self, patient_client, stored):
        assert patient_client.get(BASE).status_code == 403
        assert patient_client.put(f"{BOOKED}/en", json={"title": "t", "body": "b"}).status_code == 403
        assert patient_client.delete(f"{BOOKED}/en").status_code == 403
        assert patient_client.patch(BOOKED, json={"pushEnabled": False}).status_code == 403
        assert patient_client.post(f"{BOOKED}/en/preview", json={"title": "t", "body": "b"}).status_code == 403

    def test_therapists_are_forbidden(self, therapist_client, stored):
        assert therapist_client.get(BASE).status_code == 403

    def test_anonymous_is_refused(self, client, stored):
        assert client.get(BASE).status_code in (401, 403)
