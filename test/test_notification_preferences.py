"""GET/PUT /notifications/preferences and the dispatcher honouring them."""

from types import SimpleNamespace

import pytest

from app.services.notification_events import NotificationCategory
from app.services.notification_preferences import get_preferences, push_allowed
from app.services.push import dispatch

from .conftest import MOCK_PATIENT
from .test_push_dispatch import FakeProvider, _device, _notification

URL = "/api/v1/notifications/preferences"


def _row(category, push):
    return SimpleNamespace(userId="patient-1", category=category, push=push)


def _by_category(response):
    return {p["category"]: p for p in response.json()["preferences"]}


class TestGet:
    def test_requires_authentication(self, client):
        assert client.get(URL).status_code == 401

    def test_admin_is_refused(self, admin_client, mock_db):
        assert admin_client.get(URL).status_code == 403
        mock_db.notificationpreference.find_many.assert_not_awaited()

    def test_everything_is_on_by_default_in_contract_order(
        self, patient_client, mock_db
    ):
        mock_db.notificationpreference.find_many.return_value = []

        response = patient_client.get(URL)

        assert response.status_code == 200
        assert response.json() == {
            "preferences": [
                {"category": "BOOKINGS", "push": True, "locked": True},
                {"category": "PAYMENTS", "push": True, "locked": True},
                {"category": "ACCOUNT", "push": True, "locked": True},
                {"category": "REWARDS", "push": True, "locked": False},
                {"category": "REMINDERS", "push": True, "locked": False},
            ]
        }

    def test_therapists_have_preferences_too(self, therapist_client, mock_db):
        mock_db.notificationpreference.find_many.return_value = []

        assert therapist_client.get(URL).status_code == 200

    def test_a_stored_off_switch_is_reported(self, patient_client, mock_db):
        mock_db.notificationpreference.find_many.return_value = [
            _row("REMINDERS", False)
        ]

        prefs = _by_category(patient_client.get(URL))

        assert prefs["REMINDERS"]["push"] is False
        assert prefs["REWARDS"]["push"] is True

    def test_a_stored_false_on_a_locked_category_still_reads_on(
        self, patient_client, mock_db
    ):
        mock_db.notificationpreference.find_many.return_value = [
            _row("PAYMENTS", False)
        ]

        prefs = _by_category(patient_client.get(URL))

        assert prefs["PAYMENTS"] == {
            "category": "PAYMENTS",
            "push": True,
            "locked": True,
        }

    def test_only_the_callers_rows_are_read(self, patient_client, mock_db):
        mock_db.notificationpreference.find_many.return_value = []

        patient_client.get(URL)

        where = mock_db.notificationpreference.find_many.await_args.kwargs["where"]
        assert where == {"userId": MOCK_PATIENT.id}


class TestPut:
    def test_requires_authentication(self, client):
        body = {"preferences": [{"category": "REMINDERS", "push": False}]}
        assert client.put(URL, json=body).status_code == 401

    def test_admin_is_refused(self, admin_client, mock_db):
        body = {"preferences": [{"category": "REMINDERS", "push": False}]}

        assert admin_client.put(URL, json=body).status_code == 403
        mock_db.notificationpreference.upsert.assert_not_awaited()

    def test_switching_a_category_off_is_stored_and_returned(
        self, patient_client, mock_db
    ):
        mock_db.notificationpreference.find_many.return_value = [
            _row("REMINDERS", False)
        ]

        response = patient_client.put(
            URL, json={"preferences": [{"category": "REMINDERS", "push": False}]}
        )

        assert response.status_code == 200
        assert _by_category(response)["REMINDERS"]["push"] is False
        call = mock_db.notificationpreference.upsert.await_args.kwargs
        assert call["where"] == {
            "userId_category": {"userId": "patient-1", "category": "REMINDERS"}
        }
        assert call["data"]["create"] == {
            "userId": "patient-1",
            "category": "REMINDERS",
            "push": False,
        }
        assert call["data"]["update"] == {"push": False}

    def test_switching_back_on_is_stored(self, patient_client, mock_db):
        mock_db.notificationpreference.find_many.return_value = []

        response = patient_client.put(
            URL, json={"preferences": [{"category": "REWARDS", "push": True}]}
        )

        assert response.status_code == 200
        assert _by_category(response)["REWARDS"]["push"] is True
        call = mock_db.notificationpreference.upsert.await_args.kwargs
        assert call["data"]["update"] == {"push": True}

    def test_several_categories_in_one_request(self, patient_client, mock_db):
        mock_db.notificationpreference.find_many.return_value = []

        patient_client.put(
            URL,
            json={
                "preferences": [
                    {"category": "REWARDS", "push": False},
                    {"category": "REMINDERS", "push": False},
                ]
            },
        )

        assert mock_db.notificationpreference.upsert.await_count == 2

    @pytest.mark.parametrize("category", ["BOOKINGS", "PAYMENTS", "ACCOUNT"])
    def test_a_locked_category_cannot_be_switched_off(
        self, patient_client, mock_db, category
    ):
        response = patient_client.put(
            URL, json={"preferences": [{"category": category, "push": False}]}
        )

        assert response.status_code == 422
        assert category in response.json()["detail"]
        mock_db.notificationpreference.upsert.assert_not_awaited()

    def test_a_locked_category_may_be_confirmed_on_without_a_write(
        self, patient_client, mock_db
    ):
        mock_db.notificationpreference.find_many.return_value = []

        response = patient_client.put(
            URL, json={"preferences": [{"category": "BOOKINGS", "push": True}]}
        )

        assert response.status_code == 200
        mock_db.notificationpreference.upsert.assert_not_awaited()

    def test_an_unknown_category_is_422(self, patient_client, mock_db):
        response = patient_client.put(
            URL, json={"preferences": [{"category": "SPAM", "push": False}]}
        )

        assert response.status_code == 422
        mock_db.notificationpreference.upsert.assert_not_awaited()

    def test_one_bad_entry_rejects_the_whole_request(self, patient_client, mock_db):
        response = patient_client.put(
            URL,
            json={
                "preferences": [
                    {"category": "REMINDERS", "push": False},
                    {"category": "PAYMENTS", "push": False},
                ]
            },
        )

        assert response.status_code == 422
        mock_db.notificationpreference.upsert.assert_not_awaited()

    def test_a_malformed_body_is_422(self, patient_client):
        malformed = {"preferences": [{"push": True}]}

        assert patient_client.put(URL, json=malformed).status_code == 422
        assert patient_client.put(URL, json={}).status_code == 422


class TestService:
    async def test_defaults_without_rows(self, mock_db):
        mock_db.notificationpreference.find_many.return_value = []

        prefs = await get_preferences(mock_db, "patient-1")

        assert [p.category for p in prefs] == list(NotificationCategory)
        assert all(p.push for p in prefs)

    @pytest.mark.parametrize(
        ("category", "row", "expected"),
        [
            (NotificationCategory.REMINDERS, None, True),
            (NotificationCategory.REMINDERS, _row("REMINDERS", True), True),
            (NotificationCategory.REMINDERS, _row("REMINDERS", False), False),
            (NotificationCategory.REWARDS, _row("REWARDS", False), False),
        ],
    )
    async def test_push_allowed_reads_the_stored_switch(
        self, mock_db, category, row, expected
    ):
        mock_db.notificationpreference.find_unique.return_value = row

        assert await push_allowed(mock_db, "patient-1", category) is expected

    @pytest.mark.parametrize(
        "category",
        [
            NotificationCategory.BOOKINGS,
            NotificationCategory.PAYMENTS,
            NotificationCategory.ACCOUNT,
        ],
    )
    async def test_locked_categories_are_allowed_without_a_query(
        self, mock_db, category
    ):
        mock_db.notificationpreference.find_unique.return_value = _row(
            category.value, False
        )

        assert await push_allowed(mock_db, "patient-1", category) is True
        mock_db.notificationpreference.find_unique.assert_not_awaited()


class TestDispatcherHonoursPreferences:
    @pytest.fixture
    def provider(self, monkeypatch):
        fake = FakeProvider()
        monkeypatch.setattr(dispatch, "get_push_provider", lambda: fake)
        return fake

    @pytest.fixture
    def recipient(self, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        mock_db.devicetoken.find_many.return_value = [_device("token-a-" + "a" * 40)]

    async def test_a_switched_off_category_is_not_pushed(
        self, mock_db, provider, recipient
    ):
        mock_db.notificationpreference.find_unique.return_value = _row("REWARDS", False)

        await dispatch.push_notification(
            mock_db, _notification(type="POINTS_MATURED", refType="POINTS")
        )

        assert provider.sent == []

    async def test_a_switched_on_category_is_pushed(self, mock_db, provider, recipient):
        mock_db.notificationpreference.find_unique.return_value = _row("REWARDS", True)

        await dispatch.push_notification(
            mock_db, _notification(type="POINTS_MATURED", refType="POINTS")
        )

        assert len(provider.sent) == 1

    async def test_no_row_means_pushed(self, mock_db, provider, recipient):
        mock_db.notificationpreference.find_unique.return_value = None

        await dispatch.push_notification(
            mock_db, _notification(type="POINTS_MATURED", refType="POINTS")
        )

        assert len(provider.sent) == 1

    async def test_a_locked_category_ignores_a_stored_false(
        self, mock_db, provider, recipient
    ):
        mock_db.notificationpreference.find_unique.return_value = _row("BOOKINGS", False)

        await dispatch.push_notification(mock_db, _notification())

        assert len(provider.sent) == 1
        mock_db.notificationpreference.find_unique.assert_not_awaited()
