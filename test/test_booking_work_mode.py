"""SCRUM-149: a booking of a kind the therapist's work mode does not offer is
refused, before any session or payment row exists. Existing therapists default
to home visits only, so nothing changes for them."""

from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app import get_current_user, get_db, settings
from app.exceptions import register_exception_handlers
from app.routers import payments_router, sessions_router
from app.services.clinic_owner import check_booking_type
from app.services.session import create_session

from .conftest import MOCK_PATIENT, MOCK_PAYMENT, MOCK_SESSION, MOCK_THERAPIST_PROFILE

BOOKING = {
    "therapistId": "therapist-1",
    "date": "2099-07-01T10:00:00",
    "time": "10:00",
    "type": "HOME_VISIT",
    "address": "House 12, Baneshwor, Kathmandu",
    "fee": 1500.0,
}


def _therapist(**fields):
    base = {**vars(MOCK_THERAPIST_PROFILE), "listingType": "BOOKABLE"}
    return SimpleNamespace(**{**base, **fields})


def _data(**fields):
    # create_session takes a real datetime, the routes parse the string into one.
    return {**BOOKING, "date": datetime(2099, 7, 1, 10, 0), "patientId": "patient-1", **fields}


def _ready(mock_db, **therapist_fields):
    mock_db.therapist.find_unique.return_value = _therapist(**therapist_fields)
    mock_db.patientprofile.find_unique.return_value = SimpleNamespace(city="Kathmandu")
    mock_db.session.count.return_value = 0
    mock_db.session.find_many.return_value = []
    mock_db.session.create.return_value = MOCK_SESSION
    mock_db.payment.create.return_value = MOCK_PAYMENT


def _api_client(mock_db) -> TestClient:
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(sessions_router, prefix="/api/v1")
    app.include_router(payments_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: MOCK_PATIENT
    return TestClient(app, raise_server_exceptions=False)


# --- the rule ----------------------------------------------------------------


@pytest.mark.parametrize(
    "mode, visit_type, allowed",
    [
        ("HOME_VISIT", "HOME_VISIT", True),
        ("HOME_VISIT", "CLINIC", False),
        ("CLINIC", "HOME_VISIT", False),
        ("CLINIC", "CLINIC", True),
        ("BOTH", "HOME_VISIT", True),
        ("BOTH", "CLINIC", True),
        (None, "HOME_VISIT", True),
        (None, "CLINIC", False),
    ],
)
def test_check_booking_type_table(mode, visit_type, allowed):
    therapist = SimpleNamespace(workMode=mode)

    if allowed:
        check_booking_type(therapist, visit_type)
    else:
        with pytest.raises(HTTPException) as exc:
            check_booking_type(therapist, visit_type)
        assert exc.value.status_code == 422


def test_a_therapist_row_without_a_work_mode_counts_as_home_visits():
    check_booking_type(SimpleNamespace(), "HOME_VISIT")


# --- through create_session --------------------------------------------------


async def test_a_clinic_only_therapist_refuses_a_home_visit_before_any_write(mock_db):
    _ready(mock_db, workMode="CLINIC")

    with pytest.raises(HTTPException) as exc:
        await create_session(mock_db, _data())

    assert exc.value.detail["code"] == "HOME_VISITS_NOT_OFFERED"
    mock_db.session.create.assert_not_awaited()


async def test_a_home_visit_only_therapist_refuses_a_clinic_booking(mock_db):
    _ready(mock_db, workMode="HOME_VISIT")

    with pytest.raises(HTTPException) as exc:
        await create_session(mock_db, _data(type="CLINIC"))

    assert exc.value.detail["code"] == "CLINIC_VISITS_NOT_OFFERED"
    mock_db.session.create.assert_not_awaited()


async def test_a_therapist_with_both_modes_books_a_home_visit(mock_db):
    _ready(mock_db, workMode="BOTH")

    await create_session(mock_db, _data())

    mock_db.session.create.assert_awaited_once()


async def test_the_default_is_unchanged_for_an_existing_therapist(mock_db):
    _ready(mock_db)

    await create_session(mock_db, _data())

    mock_db.session.create.assert_awaited_once()


async def test_the_type_is_matched_case_insensitively(mock_db):
    _ready(mock_db, workMode="CLINIC")

    with pytest.raises(HTTPException) as exc:
        await create_session(mock_db, _data(type="home_visit"))

    assert exc.value.detail["code"] == "HOME_VISITS_NOT_OFFERED"


# --- through the routes ------------------------------------------------------


def _assert_refused(response, code):
    body = response.json()
    assert response.status_code == 422, response.text
    assert body["detail"]["code"] == code
    assert body["message"] == body["detail"]["message"]


def test_post_sessions_is_a_422_with_the_code(mock_db):
    _ready(mock_db, workMode="CLINIC")

    response = _api_client(mock_db).post("/api/v1/sessions", json=BOOKING)

    _assert_refused(response, "HOME_VISITS_NOT_OFFERED")
    mock_db.session.create.assert_not_awaited()


@pytest.mark.parametrize("method", ["CASH", "ESEWA"])
def test_payments_process_creates_no_session_or_payment(mock_db, monkeypatch, method):
    monkeypatch.setattr(settings, "esewa_secret_key", "8gBm/:&EnhH.1/q")
    monkeypatch.setattr(settings, "esewa_product_code", "EPAYTEST")
    monkeypatch.setattr(settings, "esewa_env", "uat")
    _ready(mock_db, workMode="CLINIC")

    response = _api_client(mock_db).post(
        "/api/v1/payments/process", json={**BOOKING, "paymentMethod": method}
    )

    _assert_refused(response, "HOME_VISITS_NOT_OFFERED")
    mock_db.session.create.assert_not_awaited()
    mock_db.payment.create.assert_not_awaited()


def test_a_default_therapist_still_books_through_the_route(mock_db):
    _ready(mock_db)

    response = _api_client(mock_db).post("/api/v1/sessions", json=BOOKING)

    assert response.status_code == 201, response.text
