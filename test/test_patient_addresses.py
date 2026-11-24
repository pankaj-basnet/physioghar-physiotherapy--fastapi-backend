from datetime import datetime
from types import SimpleNamespace

from .conftest import NOW


PROFILE = SimpleNamespace(id="profile-1", userId="patient-1")


def address_row(**overrides):
    fields = {
        "id": "address-1",
        "patientId": "profile-1",
        "label": "Home",
        "address": "10 Example Road",
        "city": "Kathmandu",
        "latitude": None,
        "longitude": None,
        "landmark": None,
        "isDefault": False,
        "createdAt": NOW,
        "updatedAt": NOW,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def test_first_saved_address_becomes_default(patient_client, mock_db):
    mock_db.patientprofile.find_unique.return_value = PROFILE
    mock_db.patientaddress.create.side_effect = lambda **kw: address_row(
        **kw["data"]
    )

    response = patient_client.post(
        "/api/v1/patients/me/addresses",
        json={
            "label": "Home",
            "address": "10 Example Road",
            "city": "Kathmandu",
        },
    )

    assert response.status_code == 201
    assert response.json()["isDefault"] is True
    assert mock_db.patientaddress.create.await_args.kwargs["data"]["patientId"] == PROFILE.id


def test_updating_another_patients_address_returns_404(patient_client, mock_db):
    mock_db.patientprofile.find_unique.return_value = PROFILE
    mock_db.patientaddress.find_unique.return_value = address_row(
        patientId="another-profile"
    )

    response = patient_client.put(
        "/api/v1/patients/me/addresses/address-1",
        json={"label": "New label"},
    )

    assert response.status_code == 404
    mock_db.patientaddress.update.assert_not_awaited()


def test_deleting_default_promotes_another_address(patient_client, mock_db):
    mock_db.patientprofile.find_unique.return_value = PROFILE
    mock_db.patientaddress.find_unique.return_value = address_row(isDefault=True)
    mock_db.patientaddress.find_many.return_value = [
        address_row(id="address-2", isDefault=False)
    ]

    response = patient_client.delete(
        "/api/v1/patients/me/addresses/address-1"
    )

    assert response.status_code == 200
    mock_db.patientaddress.update.assert_awaited_once_with(
        where={"id": "address-2"},
        data={"isDefault": True},
    )