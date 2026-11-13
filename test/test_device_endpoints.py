"""POST /notifications/devices, /devices/unregister and the logout/password purge."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from .conftest import MOCK_PATIENT, NOW

DEVICES = "/api/v1/notifications/devices"
UNREGISTER = "/api/v1/notifications/devices/unregister"
TOKEN = "f" * 40


def _device(**overrides):
    fields = {
        "id": "device-1",
        "userId": "patient-1",
        "token": TOKEN,
        "platform": "android",
        "locale": "en",
        "appVersion": "1.0.0",
        "lastSeenAt": NOW,
        "createdAt": datetime(2026, 11, 3, 10, 0, 0),
    }
    return SimpleNamespace(**{**fields, **overrides})


def _body(**overrides):
    return {
        "token": TOKEN,
        "platform": "android",
        "locale": "en",
        "appVersion": "1.0.0",
        **overrides,
    }


class TestAccess:
    def test_register_requires_authentication(self, client):
        assert client.post(DEVICES, json=_body()).status_code == 401

    def test_unregister_requires_authentication(self, client):
        assert client.post(UNREGISTER, json={"token": TOKEN}).status_code == 401

    def test_admin_cannot_register(self, admin_client, mock_db):
        assert admin_client.post(DEVICES, json=_body()).status_code == 403
        mock_db.devicetoken.upsert.assert_not_awaited()

    def test_admin_cannot_unregister(self, admin_client, mock_db):
        assert admin_client.post(UNREGISTER, json={"token": TOKEN}).status_code == 403
        mock_db.devicetoken.delete_many.assert_not_awaited()

    @pytest.mark.parametrize("fixture", ["patient_client", "therapist_client"])
    def test_patient_and_therapist_can_register(self, fixture, request, mock_db):
        mock_db.devicetoken.upsert.return_value = _device()

        response = request.getfixturevalue(fixture).post(DEVICES, json=_body())

        assert response.status_code == 200


class TestRegister:
    def test_returns_the_contract_shape(self, patient_client, mock_db):
        mock_db.devicetoken.upsert.return_value = _device(locale="ne")

        response = patient_client.post(DEVICES, json=_body(locale="ne"))

        assert response.status_code == 200
        assert response.json() == {
            "id": "device-1",
            "platform": "android",
            "locale": "ne",
            "createdAt": "2026-11-03T10:00:00",
        }

    def test_upserts_by_token_for_the_caller(self, patient_client, mock_db):
        mock_db.devicetoken.upsert.return_value = _device()

        patient_client.post(DEVICES, json=_body(platform="ios"))

        kwargs = mock_db.devicetoken.upsert.await_args.kwargs
        assert kwargs["where"] == {"token": TOKEN}
        assert kwargs["data"]["create"]["userId"] == MOCK_PATIENT.id
        assert kwargs["data"]["create"]["platform"] == "ios"

    def test_a_token_held_by_another_user_is_reassigned_to_the_caller(
        self, patient_client, mock_db
    ):
        mock_db.devicetoken.upsert.return_value = _device()

        patient_client.post(DEVICES, json=_body())

        update = mock_db.devicetoken.upsert.await_args.kwargs["data"]["update"]
        assert update["userId"] == MOCK_PATIENT.id

    def test_locale_defaults_to_en_and_unknown_is_stored_as_en(
        self, patient_client, mock_db
    ):
        mock_db.devicetoken.upsert.return_value = _device()
        body = _body()
        del body["locale"]

        patient_client.post(DEVICES, json=body)
        patient_client.post(DEVICES, json=_body(locale="fr"))

        for call in mock_db.devicetoken.upsert.await_args_list:
            assert call.kwargs["data"]["create"]["locale"] == "en"

    def test_an_over_long_locale_is_stored_as_en(self, patient_client, mock_db):
        mock_db.devicetoken.upsert.return_value = _device()

        response = patient_client.post(DEVICES, json=_body(locale="x" * 64))

        assert response.status_code == 200
        create = mock_db.devicetoken.upsert.await_args.kwargs["data"]["create"]
        assert create["locale"] == "en"

    @pytest.mark.parametrize(
        "body",
        [
            _body(token="short"),
            _body(token="x" * 4097),
            _body(platform="web"),
            _body(platform=""),
        ],
    )
    def test_invalid_payloads_are_rejected(self, patient_client, mock_db, body):
        assert patient_client.post(DEVICES, json=body).status_code == 422
        mock_db.devicetoken.upsert.assert_not_awaited()

    def test_token_length_bounds_are_inclusive(self, patient_client, mock_db):
        mock_db.devicetoken.upsert.return_value = _device()

        assert patient_client.post(DEVICES, json=_body(token="x" * 20)).status_code == 200
        assert (
            patient_client.post(DEVICES, json=_body(token="x" * 4096)).status_code == 200
        )


class TestUnregister:
    def test_returns_204_and_deletes_only_the_callers_token(
        self, patient_client, mock_db
    ):
        response = patient_client.post(UNREGISTER, json={"token": TOKEN})

        assert response.status_code == 204
        mock_db.devicetoken.delete_many.assert_awaited_once_with(
            where={"token": TOKEN, "userId": MOCK_PATIENT.id}
        )

    def test_is_idempotent_for_an_unknown_token(self, patient_client, mock_db):
        mock_db.devicetoken.delete_many.return_value = 0

        assert patient_client.post(UNREGISTER, json={"token": TOKEN}).status_code == 204

    def test_rejects_a_malformed_token(self, patient_client, mock_db):
        assert patient_client.post(UNREGISTER, json={"token": "short"}).status_code == 422
        mock_db.devicetoken.delete_many.assert_not_awaited()


class TestPurge:
    def test_logout_all_deletes_every_device_of_the_user(self, patient_client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT

        assert patient_client.post("/api/v1/auth/logout-all").status_code == 204

        mock_db.devicetoken.delete_many.assert_awaited_once_with(
            where={"userId": MOCK_PATIENT.id}
        )

    def test_plain_logout_keeps_devices(self, patient_client, mock_db):
        assert patient_client.post("/api/v1/auth/logout").status_code == 204

        mock_db.devicetoken.delete_many.assert_not_awaited()

    @patch("app.routers.auth.verify_password", side_effect=[True, False])
    def test_change_password_keeps_the_users_devices(
        self, _verify, patient_client, mock_db
    ):
        mock_db.user.update.return_value = MOCK_PATIENT

        response = patient_client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "secret123", "new_password": "Newpass456!"},
        )

        assert response.status_code == 204
        mock_db.devicetoken.delete_many.assert_not_awaited()

    @patch("app.routers.auth.verify_password", return_value=False)
    def test_a_rejected_password_change_keeps_devices(
        self, _verify, patient_client, mock_db
    ):
        patient_client.post(
            "/api/v1/auth/change-password",
            json={"current_password": "wrong", "new_password": "Newpass456!"},
        )

        mock_db.devicetoken.delete_many.assert_not_awaited()

    def test_reset_password_deletes_the_users_devices(self, client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_PATIENT
        mock_db.emailverification.find_first.return_value = SimpleNamespace(
            id="otp-reset-1",
            code="654321",
            expiresAt=datetime.now(timezone.utc) + timedelta(minutes=5),
        )

        response = client.post(
            "/api/v1/auth/reset-password",
            json={"email": "patient@test.com", "code": "654321", "new_password": "Newpass456!"},
        )

        assert response.status_code == 204
        mock_db.devicetoken.delete_many.assert_awaited_once_with(
            where={"userId": MOCK_PATIENT.id}
        )
