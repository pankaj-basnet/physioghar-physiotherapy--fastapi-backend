"""SCRUM-136: a therapist who is not verified cannot be booked.

Listings and the public profile already hide them; a direct booking for their id
(``POST /sessions``, ``POST /payments/process``, package scheduling all go
through ``create_session``) is refused too.
"""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import get_db
from app.routers import therapists_router

from .conftest import (
    MOCK_PATIENT,
    MOCK_SESSION,
    MOCK_THERAPIST_PROFILE,
    MOCK_THERAPIST_USER,
)
from app.services.auth import create_access_token


def _user(base, **over):
    return SimpleNamespace(**{**vars(base), **over})


PENDING = _user(MOCK_THERAPIST_USER, status="PENDING")
REJECTED = _user(MOCK_THERAPIST_USER, status="REJECTED")
APPROVED = _user(MOCK_THERAPIST_USER, status="APPROVED")

_app = FastAPI()
_app.include_router(therapists_router, prefix="/api/v1")


@pytest.fixture
def api(mock_db):
    _app.dependency_overrides[get_db] = lambda: mock_db
    with TestClient(_app, raise_server_exceptions=False) as c:
        yield c
    _app.dependency_overrides.clear()


def _bearer(user):
    token = create_access_token(user.id, role=user.role, token_version=0)
    return {"Authorization": f"Bearer {token}"}


def _profile_owned_by(owner):
    return SimpleNamespace(
        **{**vars(MOCK_THERAPIST_PROFILE), "listingType": "BOOKABLE", "user": owner}
    )


BOOKING = {
    "therapistId": "therapist-1",
    "date": "2999-01-01",
    "time": "10:00",
    "type": "home_visit",
    "address": "Baneshwor",
    "fee": 1500,
}


@pytest.mark.parametrize("owner", [PENDING, REJECTED], ids=["pending", "rejected"])
def test_a_direct_booking_for_an_unverified_therapist_is_refused(
    patient_client, mock_db, owner
):
    mock_db.therapist.find_unique.return_value = _profile_owned_by(owner)

    response = patient_client.post("/api/v1/sessions", json=BOOKING)

    assert response.status_code == 400
    assert response.json()["detail"] == "This therapist is not available for booking."
    mock_db.session.create.assert_not_awaited()


def test_an_approved_therapist_is_still_bookable(patient_client, mock_db):
    mock_db.therapist.find_unique.return_value = _profile_owned_by(APPROVED)
    mock_db.session.count.return_value = 0
    mock_db.session.create.return_value = MOCK_SESSION

    response = patient_client.post("/api/v1/sessions", json=BOOKING)

    assert response.status_code == 201, response.text


def test_the_listing_only_asks_for_approved_therapists(client, mock_db):
    mock_db.therapist.find_many.return_value = []
    mock_db.therapist.count.return_value = 0

    client.get("/api/v1/therapists")

    where = mock_db.therapist.find_many.await_args.kwargs["where"]
    assert where["user"] == {"status": "APPROVED"}


@pytest.mark.parametrize("owner", [PENDING, REJECTED], ids=["pending", "rejected"])
def test_the_profile_of_an_unverified_therapist_is_404_for_everyone_but_them(
    api, mock_db, owner
):
    mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
    outcomes = {}
    for label, caller in (("patient", MOCK_PATIENT), ("other_therapist", _user(APPROVED, id="other"))):
        mock_db.user.find_unique.side_effect = lambda where, _c=caller, **kw: (
            _c if where["id"] == _c.id else owner
        )
        outcomes[label] = api.get(
            "/api/v1/therapists/therapist-1", headers=_bearer(caller)
        ).status_code
    mock_db.user.find_unique.side_effect = None
    mock_db.user.find_unique.return_value = owner
    anonymous = api.get("/api/v1/therapists/therapist-1").status_code

    assert outcomes == {"patient": 404, "other_therapist": 404}
    assert anonymous == 404
