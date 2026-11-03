"""Copy and registry entries for the visit-reminder notification types."""

import pytest

from app.services.notification_events import (
    CATEGORY_BY_TYPE,
    Audience,
    NotificationCategory,
    NotificationType,
)
from app.services.notification_template_store import render_notification
from app.services.notification_templates import (
    DEFAULT_TEMPLATES,
    render_template,
    validate_placeholders,
)

BASE = "/api/v1/admin/notification-templates"
REMINDERS = (NotificationType.SESSION_REMINDER_24H, NotificationType.SESSION_REMINDER_1H)
VARIANTS = [(type_, audience) for type_ in REMINDERS for audience in Audience]


def test_reminder_types_are_in_the_reminders_category():
    for type_ in REMINDERS:
        assert CATEGORY_BY_TYPE[type_] is NotificationCategory.REMINDERS


def test_each_reminder_has_a_template_for_both_audiences():
    assert {key for key in DEFAULT_TEMPLATES if key[0] in REMINDERS} == set(VARIANTS)


@pytest.mark.parametrize(("type_", "audience"), VARIANTS)
def test_the_default_copy_only_uses_its_own_placeholders(type_, audience):
    definition = DEFAULT_TEMPLATES[(type_, audience)]

    assert validate_placeholders(definition.title, definition.names) == []
    assert validate_placeholders(definition.body, definition.names) == []


@pytest.mark.parametrize(("type_", "audience"), VARIANTS)
def test_the_examples_render_to_clean_copy(type_, audience):
    definition = DEFAULT_TEMPLATES[(type_, audience)]
    values = {p.name: p.example for p in definition.placeholders}

    body = render_template(definition.body, values, definition.names)

    assert "{" not in body and "  " not in body
    assert "Sat, 14 Jun at 10:00" in body


def test_patients_hear_the_therapist_and_therapists_hear_the_patient():
    for type_ in REMINDERS:
        patient = DEFAULT_TEMPLATES[(type_, Audience.PATIENT)]
        therapist = DEFAULT_TEMPLATES[(type_, Audience.THERAPIST)]
        assert "{therapist_name}" in patient.body
        assert "{verb}" in patient.body
        assert "{patient_name}" in therapist.body


async def test_the_24h_copy_renders_for_a_home_visit(mock_db):
    mock_db.notificationtemplate.find_many.return_value = []
    mock_db.notificationtypesetting.find_many.return_value = []
    mock_db.devicetoken.find_first.return_value = None

    rendered = await render_notification(
        mock_db,
        NotificationType.SESSION_REMINDER_24H,
        Audience.PATIENT,
        {
            "therapist_name": "Anita Sharma",
            "verb": "will visit you",
            "when": "Sat, 14 Jun at 10:00",
        },
        "patient-1",
    )

    assert rendered.title == "Visit tomorrow"
    assert rendered.body == "Reminder: Anita Sharma will visit you on Sat, 14 Jun at 10:00."
    assert rendered.push_enabled is True


class TestAdminList:
    @pytest.mark.parametrize(("type_", "audience"), VARIANTS)
    def test_the_reminders_are_editable_in_the_admin_list(
        self, admin_client, mock_db, type_, audience
    ):
        mock_db.notificationtemplate.find_many.return_value = []
        mock_db.notificationtypesetting.find_many.return_value = []

        templates = admin_client.get(BASE).json()["templates"]

        entry = next(
            t for t in templates if (t["type"], t["audience"]) == (type_, audience)
        )
        definition = DEFAULT_TEMPLATES[(type_, audience)]
        assert entry["category"] == "REMINDERS"
        assert entry["default"] == {"title": definition.title, "body": definition.body}
        assert [p["name"] for p in entry["placeholders"]] == [
            p.name for p in definition.placeholders
        ]
        assert entry["locales"]["en"]["isOverride"] is False
        assert entry["locales"]["ne"] is None

    def test_an_unknown_placeholder_in_a_reminder_is_rejected(
        self, admin_client, mock_db
    ):
        response = admin_client.put(
            f"{BASE}/SESSION_REMINDER_1H/PATIENT/en",
            json={"title": "Soon", "body": "See you {nothing}."},
        )

        assert response.status_code == 422
        assert response.json()["detail"]["unknownPlaceholders"] == ["nothing"]
        mock_db.notificationtemplate.upsert.assert_not_awaited()

    def test_a_valid_reminder_preview_renders_with_the_examples(self, admin_client):
        response = admin_client.post(
            f"{BASE}/SESSION_REMINDER_1H/THERAPIST/en/preview",
            json={"title": "Soon", "body": "{patient_name} at {when}."},
        )

        assert response.status_code == 200
        assert response.json() == {
            "title": "Soon",
            "body": "Ramesh Karki at Sat, 14 Jun at 10:00.",
        }
