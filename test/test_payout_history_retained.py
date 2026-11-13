"""A therapist with any payout request cannot be deleted, by herself or by an admin."""

from types import SimpleNamespace

import pytest

REFUSAL = "This account has payout history and cannot be deleted; contact support"

THERAPIST = SimpleNamespace(id="therapist-1", userId="therapist-user-1")
THERAPIST_USER = SimpleNamespace(id="therapist-user-1", role="THERAPIST")

# (client fixture, method, path, body) for every way a therapist row can be deleted.
PATHS = {
    "own account": ("therapist_client", "post", "/api/v1/auth/delete-account", {}),
    "own profile": ("therapist_client", "delete", "/api/v1/therapists/therapist-1", None),
    "admin therapist": ("admin_client", "delete", "/api/v1/admin/therapists/therapist-1", None),
    "admin performance": ("admin_client", "delete", "/api/v1/admin/performance/therapist-1", None),
}


@pytest.fixture(autouse=True)
def _therapist(mock_db):
    mock_db.therapist.find_unique.return_value = THERAPIST
    mock_db.user.find_unique.return_value = THERAPIST_USER
    mock_db.patientprofile.find_unique.return_value = None


def call(request, key):
    fixture, method, path, body = PATHS[key]
    client = request.getfixturevalue(fixture)
    return getattr(client, method)(path, **({"json": body} if body is not None else {}))


@pytest.mark.parametrize("key", PATHS)
class TestDeletion:
    def test_refused_when_she_has_a_payout_request(self, request, mock_db, key):
        mock_db.payoutrequest.count.return_value = 1

        response = call(request, key)

        assert response.status_code == 409
        assert response.json()["detail"] == REFUSAL
        mock_db.user.delete.assert_not_awaited()
        mock_db.therapist.delete.assert_not_awaited()
        mock_db.payoutaccount.delete_many.assert_not_awaited()
        mock_db.payoutrequest.count.assert_awaited_once_with(where={"therapistId": "therapist-1"})

    def test_allowed_when_she_has_none(self, request, mock_db, key):
        mock_db.payoutrequest.count.return_value = 0

        response = call(request, key)

        assert response.status_code == 204, response.text
        assert mock_db.user.delete.await_count + mock_db.therapist.delete.await_count >= 1
        # Her saved accounts would otherwise block the delete through their own key.
        mock_db.payoutaccount.delete_many.assert_awaited_once_with(
            where={"therapistId": "therapist-1"}
        )
        # Unwithdrawn bonuses too (their key is RESTRICT as well).
        mock_db.therapistbonus.delete_many.assert_awaited_once_with(
            where={"therapistId": "therapist-1"}
        )


def test_a_patient_account_is_not_asked_about_payouts(patient_client, mock_db):
    mock_db.therapist.find_unique.return_value = None

    response = patient_client.post("/api/v1/auth/delete-account", json={})

    assert response.status_code == 204
    mock_db.payoutrequest.count.assert_not_awaited()
