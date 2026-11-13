"""SCRUM-104: a patient can only book a home visit with a therapist who covers them.

The rule is distance when the booking has a pin and the therapist has
coordinates, otherwise city against city; missing data always allows. It lives
in `create_session`, the one function behind `POST /sessions` and
`POST /payments/process`, so both routes are covered.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import get_current_user, get_db, settings
from app.exceptions import register_exception_handlers
from app.models.therapist import TherapistProfileUpdate, TherapistUpdate
from app.routers import payments_router, sessions_router
from app.services import service_area_check as sac
from app.services.service_area_check import (
    DEFAULT_RADIUS_KM,
    OUTSIDE_AREA_CODE,
    OUTSIDE_AREA_MESSAGE,
    ServiceAreaError,
    check_in_service_area,
    distance_coverage,
    ensure_in_service_area,
    patient_city,
)
from app.services.session import create_session

from .conftest import MOCK_PATIENT, MOCK_PAYMENT, MOCK_SESSION, MOCK_THERAPIST_PROFILE

# Baneshwor and Thamel, Kathmandu: about 3 km apart.
BANESHWOR = {"latitude": 27.6915, "longitude": 85.3420}
THAMEL = {"latitude": 27.7154, "longitude": 85.3123}
# Biratnagar is roughly 240 km east of Kathmandu, as the crow flies.
BIRATNAGAR = {"latitude": 26.4525, "longitude": 87.2718}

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
    return {**BOOKING, "patientId": "patient-1", **fields}


class TestDistanceRule:
    def test_inside_the_radius_is_allowed(self):
        therapist = _therapist(**THAMEL, serviceRadiusKm=10)
        ok, distance = check_in_service_area(therapist, None, **{
            "lat": BANESHWOR["latitude"], "lng": BANESHWOR["longitude"]})
        assert ok is True
        assert 2 < distance < 5

    def test_outside_the_radius_is_refused(self):
        therapist = _therapist(**THAMEL, serviceRadiusKm=2)
        ok, distance = check_in_service_area(therapist, None, **{
            "lat": BANESHWOR["latitude"], "lng": BANESHWOR["longitude"]})
        assert ok is False
        assert distance > 2

    def test_the_boundary_itself_is_inside(self, monkeypatch):
        therapist = _therapist(**THAMEL, serviceRadiusKm=15)
        monkeypatch.setattr(sac, "haversine_km", lambda *a: 15.0)
        assert distance_coverage(therapist, 27.69, 85.34) == (True, 15.0)

        monkeypatch.setattr(sac, "haversine_km", lambda *a: 15.0001)
        assert distance_coverage(therapist, 27.69, 85.34)[0] is False

    def test_no_radius_means_the_default(self):
        therapist = _therapist(**THAMEL, serviceRadiusKm=None)
        assert DEFAULT_RADIUS_KM == 15
        assert distance_coverage(therapist, BANESHWOR["latitude"], BANESHWOR["longitude"])[0] is True
        assert distance_coverage(therapist, BIRATNAGAR["latitude"], BIRATNAGAR["longitude"])[0] is False

    def test_the_pin_beats_the_city(self):
        # Same city on paper, but the pin says the visit is far away.
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=5)
        ok, _ = check_in_service_area(
            therapist, "Kathmandu", BIRATNAGAR["latitude"], BIRATNAGAR["longitude"]
        )
        assert ok is False

    def test_a_pin_far_from_the_city_name_is_still_judged_by_distance(self):
        therapist = _therapist(city="Biratnagar", **THAMEL, serviceRadiusKm=50)
        ok, _ = check_in_service_area(
            therapist, "Biratnagar", BANESHWOR["latitude"], BANESHWOR["longitude"]
        )
        assert ok is True


class TestCityRule:
    def test_the_same_city_is_allowed_ignoring_case_and_spaces(self):
        therapist = _therapist(city="  kathmandu ")
        assert check_in_service_area(therapist, "KATHMANDU") == (True, None)

    def test_biratnagar_therapist_for_a_kathmandu_patient_is_refused(self):
        therapist = _therapist(city="Biratnagar")
        assert check_in_service_area(therapist, "Kathmandu") == (False, None)

    def test_a_pin_without_therapist_coordinates_falls_back_to_the_city(self):
        therapist = _therapist(city="Biratnagar")
        ok, _ = check_in_service_area(
            therapist, "Kathmandu", BANESHWOR["latitude"], BANESHWOR["longitude"]
        )
        assert ok is False

    @pytest.mark.parametrize(
        "patient, therapist",
        [(None, "Kathmandu"), ("", "Kathmandu"), ("  ", "Kathmandu"),
         ("Kathmandu", None), ("Kathmandu", ""), (None, None)],
    )
    def test_missing_city_on_either_side_is_allowed(self, patient, therapist):
        assert check_in_service_area(_therapist(city=therapist), patient) == (True, None)

    def test_a_therapist_without_the_new_attributes_is_allowed_by_city(self):
        # MOCK_THERAPIST_PROFILE has no latitude/longitude/serviceRadiusKm.
        assert not hasattr(MOCK_THERAPIST_PROFILE, "latitude")
        assert check_in_service_area(MOCK_THERAPIST_PROFILE, "Kathmandu")[0] is True
        assert check_in_service_area(MOCK_THERAPIST_PROFILE, "Biratnagar")[0] is False


class TestPatientCity:
    async def test_profile_city_wins(self, mock_db):
        mock_db.patientprofile.find_unique.return_value = SimpleNamespace(city=" Pokhara ")
        mock_db.user.find_unique.return_value = SimpleNamespace(city="Kathmandu")
        assert await patient_city(mock_db, "patient-1") == "Pokhara"

    async def test_falls_back_to_the_account_city(self, mock_db):
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.user.find_unique.return_value = SimpleNamespace(city="Kathmandu")
        assert await patient_city(mock_db, "patient-1") == "Kathmandu"

    async def test_nothing_known_is_none(self, mock_db):
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.user.find_unique.return_value = None
        assert await patient_city(mock_db, "patient-1") is None


class TestEnsureInServiceArea:
    async def _patient_in(self, mock_db, city):
        mock_db.patientprofile.find_unique.return_value = SimpleNamespace(city=city)

    async def test_city_mismatch_raises(self, mock_db):
        await self._patient_in(mock_db, "Kathmandu")
        with pytest.raises(ServiceAreaError) as err:
            await ensure_in_service_area(mock_db, _therapist(city="Biratnagar"), _data())
        assert str(err.value) == OUTSIDE_AREA_MESSAGE

    async def test_city_match_passes(self, mock_db):
        await self._patient_in(mock_db, "Kathmandu")
        await ensure_in_service_area(mock_db, _therapist(city="Kathmandu"), _data())

    async def test_out_of_radius_pin_raises_with_the_distance(self, mock_db):
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=3)
        with pytest.raises(ServiceAreaError) as err:
            await ensure_in_service_area(mock_db, therapist, _data(**BIRATNAGAR))
        assert err.value.distance_km > 200
        # A measured distance needs no profile lookup.
        mock_db.patientprofile.find_unique.assert_not_awaited()

    async def test_in_radius_pin_passes_even_if_the_cities_differ(self, mock_db):
        await self._patient_in(mock_db, "Lalitpur")
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=10)
        await ensure_in_service_area(mock_db, therapist, _data(**BANESHWOR))

    async def test_unknown_patient_city_is_allowed(self, mock_db):
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.user.find_unique.return_value = None
        await ensure_in_service_area(mock_db, _therapist(city="Biratnagar"), _data())

    async def test_a_clinic_visit_is_skipped(self, mock_db):
        await self._patient_in(mock_db, "Kathmandu")
        await ensure_in_service_area(
            mock_db, _therapist(city="Biratnagar"), _data(type="CLINIC")
        )

    async def test_an_info_only_therapist_is_skipped(self, mock_db):
        await self._patient_in(mock_db, "Kathmandu")
        await ensure_in_service_area(
            mock_db, _therapist(city="Biratnagar", listingType="INFO_ONLY"), _data()
        )


class TestCreateSession:
    async def test_refused_before_the_slot_check_or_any_write(self, mock_db):
        mock_db.therapist.find_unique.return_value = _therapist(city="Biratnagar")
        mock_db.patientprofile.find_unique.return_value = SimpleNamespace(city="Kathmandu")

        with pytest.raises(ServiceAreaError):
            await create_session(mock_db, _data())

        mock_db.session.count.assert_not_awaited()
        mock_db.session.create.assert_not_awaited()

    async def test_the_info_only_message_still_wins(self, mock_db):
        mock_db.therapist.find_unique.return_value = _therapist(
            city="Biratnagar", listingType="INFO_ONLY"
        )
        with pytest.raises(ValueError, match="information only"):
            await create_session(mock_db, _data())


def _api_client(mock_db) -> TestClient:
    """Both booking routes behind the production error handlers."""
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(sessions_router, prefix="/api/v1")
    app.include_router(payments_router, prefix="/api/v1")
    app.dependency_overrides[get_db] = lambda: mock_db
    app.dependency_overrides[get_current_user] = lambda: MOCK_PATIENT
    return TestClient(app, raise_server_exceptions=False)


def _outside(mock_db):
    mock_db.therapist.find_unique.return_value = _therapist(city="Biratnagar")
    mock_db.patientprofile.find_unique.return_value = SimpleNamespace(city="Kathmandu")
    mock_db.session.count.return_value = 0
    mock_db.session.find_many.return_value = []
    mock_db.session.create.return_value = MOCK_SESSION
    mock_db.payment.create.return_value = MOCK_PAYMENT
    mock_db.payment.find_unique.return_value = MOCK_PAYMENT


def _assert_outside_envelope(response):
    body = response.json()
    assert response.status_code == 422, response.text
    assert body["message"] == OUTSIDE_AREA_MESSAGE
    assert body["detail"] == {"code": OUTSIDE_AREA_CODE, "message": OUTSIDE_AREA_MESSAGE}
    assert body["success"] is False


class TestRoutes:
    def test_post_sessions_is_a_422_and_writes_nothing(self, mock_db):
        _outside(mock_db)
        response = _api_client(mock_db).post("/api/v1/sessions", json=BOOKING)

        _assert_outside_envelope(response)
        mock_db.session.create.assert_not_awaited()

    @pytest.mark.parametrize("method", ["CASH", "ESEWA"])
    def test_payments_process_is_a_422_and_creates_no_session_or_payment(
        self, mock_db, monkeypatch, method
    ):
        # The gateway is configured so that nothing but the area check can
        # stop the booking: no PENDING_HOLD session and no payment row exist.
        monkeypatch.setattr(settings, "esewa_secret_key", "8gBm/:&EnhH.1/q")
        monkeypatch.setattr(settings, "esewa_product_code", "EPAYTEST")
        monkeypatch.setattr(settings, "esewa_env", "uat")
        _outside(mock_db)
        response = _api_client(mock_db).post(
            "/api/v1/payments/process", json={**BOOKING, "paymentMethod": method}
        )

        _assert_outside_envelope(response)
        mock_db.session.create.assert_not_awaited()
        mock_db.payment.create.assert_not_awaited()

    def test_the_plain_test_app_shows_the_dict_under_detail(self, patient_client, mock_db):
        # The shared test app has no handlers: FastAPI's default envelope.
        _outside(mock_db)
        response = patient_client.post("/api/v1/sessions", json=BOOKING)

        assert response.status_code == 422
        assert response.json()["detail"]["code"] == OUTSIDE_AREA_CODE

    def test_a_same_city_booking_still_goes_through(self, patient_client, mock_db):
        _outside(mock_db)
        mock_db.therapist.find_unique.return_value = _therapist(city="kathmandu ")

        response = patient_client.post("/api/v1/sessions", json=BOOKING)

        assert response.status_code == 201, response.text
        mock_db.session.create.assert_awaited_once()

    def test_a_pin_in_range_books_a_therapist_with_coordinates(self, patient_client, mock_db):
        _outside(mock_db)
        mock_db.therapist.find_unique.return_value = _therapist(
            city="Kathmandu", **THAMEL, serviceRadiusKm=10
        )

        response = patient_client.post("/api/v1/sessions", json={**BOOKING, **BANESHWOR})

        assert response.status_code == 201, response.text

    def test_a_pin_out_of_range_is_a_422(self, patient_client, mock_db):
        _outside(mock_db)
        mock_db.therapist.find_unique.return_value = _therapist(
            city="Kathmandu", **THAMEL, serviceRadiusKm=10
        )
        mock_db.patientprofile.find_unique = AsyncMock(return_value=None)

        response = patient_client.post(
            "/api/v1/sessions", json={**BOOKING, **BIRATNAGAR}
        )

        assert response.status_code == 422
        mock_db.session.create.assert_not_awaited()


class TestListing:
    def _listed(self, mock_db, *therapists):
        mock_db.therapist.find_many.return_value = list(therapists)
        mock_db.therapist.count.return_value = len(therapists)

    def _row(self, **fields):
        from datetime import datetime

        return _therapist(
            userId="u", mediaUrls=None, clinic=None, createdAt=datetime(2024, 1, 1),
            updatedAt=datetime(2024, 1, 1), **fields
        )

    def test_without_a_point_the_new_fields_are_null(self, client, mock_db):
        self._listed(mock_db, self._row(**THAMEL, serviceRadiusKm=5))

        item = client.get("/api/v1/therapists").json()["therapists"][0]

        assert item["distanceKm"] is None
        assert item["covers"] is None

    def test_a_point_gives_distance_and_covers(self, client, mock_db):
        near = self._row(id="near", **THAMEL, serviceRadiusKm=10)
        far = self._row(id="far", **BIRATNAGAR, serviceRadiusKm=10)
        self._listed(mock_db, near, far)

        items = client.get(
            "/api/v1/therapists", params={"lat": 27.6915, "lng": 85.342}
        ).json()["therapists"]

        assert [i["id"] for i in items] == ["near", "far"]  # order unchanged
        assert items[0]["covers"] is True
        assert 2 < items[0]["distanceKm"] < 5
        assert items[1]["covers"] is False
        assert items[1]["distanceKm"] > 100

    def test_a_therapist_without_coordinates_is_unknown(self, client, mock_db):
        self._listed(mock_db, self._row())

        item = client.get(
            "/api/v1/therapists", params={"lat": 27.6915, "lng": 85.342}
        ).json()["therapists"][0]

        assert item["covers"] is None
        assert item["distanceKm"] is None

    def test_half_a_point_is_a_422(self, client, mock_db):
        response = client.get("/api/v1/therapists", params={"lat": 27.7})
        assert response.status_code == 422

    def test_a_point_outside_nepal_is_a_422(self, client, mock_db):
        response = client.get("/api/v1/therapists", params={"lat": 0, "lng": 0})
        assert response.status_code == 422


@pytest.mark.parametrize("model", [TherapistUpdate, TherapistProfileUpdate])
class TestCoverageFieldValidation:
    def test_a_sensible_area_is_accepted(self, model):
        m = model(latitude=27.7, longitude=85.3, serviceRadiusKm=25)
        assert (m.latitude, m.longitude, m.serviceRadiusKm) == (27.7, 85.3, 25)

    def test_fields_stay_optional(self, model):
        m = model()
        assert m.latitude is None and m.serviceRadiusKm is None
        assert "serviceRadiusKm" not in m.model_dump(exclude_none=True)

    @pytest.mark.parametrize("radius", [0, -5, 101, 5000])
    def test_a_radius_outside_1_to_100_is_refused(self, model, radius):
        with pytest.raises(ValidationError):
            model(serviceRadiusKm=radius)

    @pytest.mark.parametrize("radius", [1, 100])
    def test_the_radius_limits_are_inclusive(self, model, radius):
        assert model(serviceRadiusKm=radius).serviceRadiusKm == radius

    @pytest.mark.parametrize(
        "lat, lng", [(0.0, 0.0), (85.3, 27.7), (28.6139, 77.2090)]
    )
    def test_a_point_outside_nepal_is_refused(self, model, lat, lng):
        with pytest.raises(ValidationError, match="Nepal"):
            model(latitude=lat, longitude=lng)

    def test_one_coordinate_alone_is_still_allowed(self, model):
        # Not a new rule: updates have never needed both together.
        assert model(latitude=27.7).latitude == 27.7
