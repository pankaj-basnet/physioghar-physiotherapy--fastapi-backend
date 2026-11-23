"""SCRUM-104: a home visit outside the therapist's area is a soft flag.

Covered if ANY signal says so (admin link, distance, valley/city match); outside
only when a usable signal exists and every usable signal says no; missing data
allows. The exception (SCRUM-151): a therapist who saved a base point and radius
and a patient who pinned a point let the distance decide alone, an admin link
apart. Outside is a 422 `OUTSIDE_SERVICE_AREA` until the patient sends
`allowOutsideArea`, then the session is created with `outsideServiceArea`. It
lives in `create_session`, the one function behind `POST /sessions`,
`POST /payments/process` and the package scheduler, so all are covered.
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
    coverage_decision,
    distance_coverage,
    ensure_in_service_area,
    patient_city,
)
from app.services.session import create_session

from .conftest import MOCK_PATIENT, MOCK_PAYMENT, MOCK_SESSION, MOCK_THERAPIST_PROFILE

# Baneshwor and Thamel, Kathmandu: about 3 km apart.
BANESHWOR = {"latitude": 27.6915, "longitude": 85.3420}
THAMEL = {"latitude": 27.7154, "longitude": 85.3123}
# Changunarayan, Bhaktapur: about 11 km east of Thamel, still in the valley.
CHANGUNARAYAN = {"latitude": 27.7160, "longitude": 85.4280}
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
        # No city on file, so the radius is the only signal (a valley pin and a
        # valley city would be covered by the region rule instead).
        therapist = _therapist(**THAMEL, serviceRadiusKm=2, city=None)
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
        assert DEFAULT_RADIUS_KM == 25
        assert distance_coverage(therapist, BANESHWOR["latitude"], BANESHWOR["longitude"])[0] is True
        assert distance_coverage(therapist, BIRATNAGAR["latitude"], BIRATNAGAR["longitude"])[0] is False

    def test_a_radius_miss_with_a_pinned_point_is_outside_even_in_the_same_city(self):
        # SCRUM-151: a therapist who saved a base point and a radius is judged
        # by that radius alone once the patient pins a point. (Before, the
        # shared city name covered every valley patient whatever the radius.)
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=5)
        ok, distance = check_in_service_area(
            therapist, "Kathmandu", BIRATNAGAR["latitude"], BIRATNAGAR["longitude"]
        )
        assert ok is False
        assert distance > 200

    def test_a_pin_in_the_valley_beyond_a_small_radius_is_outside(self):
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=3)
        ok, distance = check_in_service_area(
            therapist, "Bhaktapur", CHANGUNARAYAN["latitude"], CHANGUNARAYAN["longitude"]
        )
        assert ok is False
        assert 10 < distance < 13

    def test_a_pin_inside_the_radius_is_covered_whatever_the_city_says(self):
        therapist = _therapist(city="Biratnagar", **THAMEL, serviceRadiusKm=10)
        ok, _ = check_in_service_area(
            therapist, "Pokhara", BANESHWOR["latitude"], BANESHWOR["longitude"]
        )
        assert ok is True

    def test_without_a_pin_the_place_rule_still_covers_a_same_region_patient(self):
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=3)
        assert check_in_service_area(therapist, "Bhaktapur") == (True, None)

    def test_a_point_without_a_saved_radius_keeps_the_any_signal_rule(self):
        # Coordinates alone (the web form, an admin) are not a chosen service
        # area: the same-city signal still covers.
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=None)
        ok, _ = check_in_service_area(
            therapist, "Kathmandu", CHANGUNARAYAN["latitude"], CHANGUNARAYAN["longitude"]
        )
        assert ok is True
        far, _ = check_in_service_area(
            therapist, "Kathmandu", BIRATNAGAR["latitude"], BIRATNAGAR["longitude"]
        )
        assert far is True

    def test_the_decision_is_one_function_for_booking_and_the_listing(self):
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=3)
        args = (therapist, ["Bhaktapur"], CHANGUNARAYAN["latitude"], CHANGUNARAYAN["longitude"])
        assert coverage_decision(*args)[0] is False
        assert check_in_service_area(
            therapist, "Bhaktapur", CHANGUNARAYAN["latitude"], CHANGUNARAYAN["longitude"]
        )[0] is False

    def test_an_admin_link_still_covers_a_pin_beyond_the_radius(self):
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=3)
        covers, _ = coverage_decision(
            therapist,
            ["Bhaktapur"],
            CHANGUNARAYAN["latitude"],
            CHANGUNARAYAN["longitude"],
            linked_areas=["Bhaktapur"],
        )
        assert covers is True

    def test_a_far_pin_with_no_other_signal_is_refused(self):
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=5)
        ok, _ = check_in_service_area(
            therapist, None, BIRATNAGAR["latitude"], BIRATNAGAR["longitude"]
        )
        assert ok is False

    def test_a_far_pin_in_another_city_is_refused(self):
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=5)
        ok, _ = check_in_service_area(
            therapist, "Biratnagar", BIRATNAGAR["latitude"], BIRATNAGAR["longitude"]
        )
        assert ok is False

    def test_twenty_km_is_inside_the_default_radius(self, monkeypatch):
        therapist = _therapist(**THAMEL)
        monkeypatch.setattr(sac, "haversine_km", lambda *a: 20.0)
        assert distance_coverage(therapist, 27.69, 85.34) == (True, 20.0)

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
        # Nothing but the pin to go on: the address names no place.
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.user.find_unique.return_value = None
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=3)
        with pytest.raises(ServiceAreaError) as err:
            await ensure_in_service_area(
                mock_db, therapist, _data(address="House 12", **BIRATNAGAR)
            )
        assert err.value.distance_km > 200

    async def test_an_in_radius_pin_needs_no_profile_lookup(self, mock_db):
        therapist = _therapist(city="Biratnagar", **THAMEL, serviceRadiusKm=10)
        assert await ensure_in_service_area(mock_db, therapist, _data(**BANESHWOR)) is False
        mock_db.patientprofile.find_unique.assert_not_awaited()

    async def test_a_pinned_distance_miss_is_refused_despite_a_valley_city_match(self, mock_db):
        await self._patient_in(mock_db, "Lalitpur")
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=3)
        with pytest.raises(ServiceAreaError):
            await ensure_in_service_area(mock_db, therapist, _data(**CHANGUNARAYAN))

    async def test_a_pinned_miss_can_be_sent_anyway_and_is_flagged(self, mock_db):
        await self._patient_in(mock_db, "Lalitpur")
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=3)
        data = _data(allowOutsideArea=True, **CHANGUNARAYAN)
        assert await ensure_in_service_area(mock_db, therapist, data) is True

    async def test_an_unpinned_booking_with_a_valley_city_match_is_allowed(self, mock_db):
        await self._patient_in(mock_db, "Lalitpur")
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=3)
        assert await ensure_in_service_area(mock_db, therapist, _data()) is False

    async def test_a_linked_area_still_allows_a_pinned_miss(self, mock_db):
        await self._patient_in(mock_db, "Bhaktapur")
        mock_db.therapistservicearea.find_many.return_value = [
            SimpleNamespace(
                therapistId="therapist-1",
                serviceArea=SimpleNamespace(name="Bhaktapur", status="Active"),
            )
        ]
        therapist = _therapist(id="therapist-1", city="Kathmandu", **THAMEL, serviceRadiusKm=3)
        assert await ensure_in_service_area(mock_db, therapist, _data(**CHANGUNARAYAN)) is False

    async def test_in_radius_pin_passes_even_if_the_cities_differ(self, mock_db):
        await self._patient_in(mock_db, "Lalitpur")
        therapist = _therapist(city="Kathmandu", **THAMEL, serviceRadiusKm=10)
        await ensure_in_service_area(mock_db, therapist, _data(**BANESHWOR))

    async def test_unknown_patient_city_is_allowed(self, mock_db):
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.user.find_unique.return_value = None
        # An address that names no place is not evidence of where they are.
        outside = await ensure_in_service_area(
            mock_db, _therapist(city="Biratnagar"), _data(address="House 12")
        )
        assert outside is False

    async def test_an_address_naming_the_valley_counts_when_there_is_no_city(self, mock_db):
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.user.find_unique.return_value = None
        # BOOKING's address ends in "Kathmandu": usable, and it says no.
        with pytest.raises(ServiceAreaError):
            await ensure_in_service_area(mock_db, _therapist(city="Biratnagar"), _data())
        outside = await ensure_in_service_area(mock_db, _therapist(city="Lalitpur"), _data())
        assert outside is False

    async def test_the_address_can_cover_a_patient_whose_profile_city_differs(self, mock_db):
        await self._patient_in(mock_db, "Pokhara")
        outside = await ensure_in_service_area(
            mock_db, _therapist(city="Kathmandu"), _data()
        )
        assert outside is False

    async def test_baneshwor_kathmandu_patient_with_a_kathmandu_therapist(self, mock_db):
        await self._patient_in(mock_db, "Baneshwor, Kathmandu")
        outside = await ensure_in_service_area(
            mock_db, _therapist(city="Kathmandu"), _data(address="House 12")
        )
        assert outside is False

    async def test_kathmandu_nepal_patient_with_a_kathmandu_therapist(self, mock_db):
        await self._patient_in(mock_db, "Kathmandu, Nepal")
        outside = await ensure_in_service_area(
            mock_db, _therapist(city="Kathmandu"), _data(address="House 12")
        )
        assert outside is False

    async def test_lalitpur_patient_with_a_kathmandu_therapist_is_one_valley(self, mock_db):
        await self._patient_in(mock_db, "Lalitpur")
        outside = await ensure_in_service_area(
            mock_db, _therapist(city="Kathmandu"), _data(address="House 12")
        )
        assert outside is False

    async def test_kathmandu_patient_with_a_biratnagar_therapist_is_outside(self, mock_db):
        await self._patient_in(mock_db, "Kathmandu")
        with pytest.raises(ServiceAreaError):
            await ensure_in_service_area(mock_db, _therapist(city="Biratnagar"), _data())

    async def test_allow_outside_area_returns_the_flag_instead_of_raising(self, mock_db):
        await self._patient_in(mock_db, "Kathmandu")
        outside = await ensure_in_service_area(
            mock_db, _therapist(city="Biratnagar"), _data(allowOutsideArea=True)
        )
        assert outside is True

    async def test_allow_outside_area_does_not_flag_a_covered_booking(self, mock_db):
        await self._patient_in(mock_db, "Kathmandu")
        outside = await ensure_in_service_area(
            mock_db, _therapist(city="Kathmandu"), _data(allowOutsideArea=True)
        )
        assert outside is False

    async def test_an_admin_link_covers_an_otherwise_outside_booking(self, mock_db):
        await self._patient_in(mock_db, "Pokhara")
        mock_db.therapistservicearea.find_many.return_value = [
            SimpleNamespace(
                therapistId="therapist-1",
                serviceArea=SimpleNamespace(name="Pokhara Metropolitan City", status="Active"),
            )
        ]
        therapist = _therapist(city="Biratnagar")
        outside = await ensure_in_service_area(mock_db, therapist, _data(address="House 12"))
        assert outside is False
        mock_db.therapistservicearea.find_many.assert_awaited_once()

    async def test_an_inactive_or_other_area_link_does_not_cover(self, mock_db):
        await self._patient_in(mock_db, "Pokhara")
        mock_db.therapistservicearea.find_many.return_value = [
            SimpleNamespace(
                therapistId="therapist-1",
                serviceArea=SimpleNamespace(name="Pokhara", status="Inactive"),
            ),
            SimpleNamespace(
                therapistId="therapist-1",
                serviceArea=SimpleNamespace(name="Dharan", status="Active"),
            ),
        ]
        with pytest.raises(ServiceAreaError):
            await ensure_in_service_area(
                mock_db, _therapist(city="Biratnagar"), _data(address="House 12")
            )

    async def test_an_admin_link_covers_a_therapist_with_no_city(self, mock_db):
        await self._patient_in(mock_db, "Pokhara")
        mock_db.therapistservicearea.find_many.return_value = [
            SimpleNamespace(
                therapistId="therapist-1",
                serviceArea=SimpleNamespace(name="Pokhara", status="Active"),
            )
        ]
        outside = await ensure_in_service_area(
            mock_db, _therapist(city=None), _data(address="House 12")
        )
        assert outside is False

    async def test_a_therapist_with_no_city_or_coordinates_is_allowed(self, mock_db):
        await self._patient_in(mock_db, "Pokhara")
        outside = await ensure_in_service_area(
            mock_db, _therapist(city=None), _data(address="House 12")
        )
        assert outside is False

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

    async def test_allowed_outside_is_created_with_the_flag(self, mock_db):
        mock_db.therapist.find_unique.return_value = _therapist(city="Biratnagar")
        mock_db.patientprofile.find_unique.return_value = SimpleNamespace(city="Kathmandu")
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        mock_db.session.create.return_value = MOCK_SESSION

        await create_session(mock_db, _data(allowOutsideArea=True))

        created = mock_db.session.create.await_args.kwargs["data"]
        assert created["outsideServiceArea"] is True

    async def test_a_covered_booking_never_carries_the_flag(self, mock_db):
        mock_db.therapist.find_unique.return_value = _therapist(city="Kathmandu")
        mock_db.patientprofile.find_unique.return_value = SimpleNamespace(city="Kathmandu")
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        mock_db.session.create.return_value = MOCK_SESSION

        result = await create_session(mock_db, _data(allowOutsideArea=True))

        created = mock_db.session.create.await_args.kwargs["data"]
        assert "outsideServiceArea" not in created  # the column defaults to false
        assert result["outsideServiceArea"] is False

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
            "/api/v1/sessions", json={**BOOKING, "address": "House 12", **BIRATNAGAR}
        )

        assert response.status_code == 422
        mock_db.session.create.assert_not_awaited()

    def test_allow_outside_area_creates_the_session_flagged(self, patient_client, mock_db):
        _outside(mock_db)

        response = patient_client.post(
            "/api/v1/sessions", json={**BOOKING, "allowOutsideArea": True}
        )

        assert response.status_code == 201, response.text
        created = mock_db.session.create.await_args.kwargs["data"]
        assert created["outsideServiceArea"] is True
        assert "allowOutsideArea" not in created

    @pytest.mark.parametrize("method", ["CASH", "ESEWA"])
    def test_payments_process_with_allow_outside_area_books_flagged(
        self, mock_db, monkeypatch, method
    ):
        monkeypatch.setattr(settings, "esewa_secret_key", "8gBm/:&EnhH.1/q")
        monkeypatch.setattr(settings, "esewa_product_code", "EPAYTEST")
        monkeypatch.setattr(settings, "esewa_env", "uat")
        _outside(mock_db)
        response = _api_client(mock_db).post(
            "/api/v1/payments/process",
            json={**BOOKING, "paymentMethod": method, "allowOutsideArea": True},
        )

        assert response.status_code != 422, response.text
        created = mock_db.session.create.await_args.kwargs["data"]
        assert created["outsideServiceArea"] is True

    def test_a_covered_booking_with_the_flag_set_stays_unflagged(self, patient_client, mock_db):
        _outside(mock_db)
        mock_db.therapist.find_unique.return_value = _therapist(city="Kathmandu")

        response = patient_client.post(
            "/api/v1/sessions", json={**BOOKING, "allowOutsideArea": True}
        )

        assert response.status_code == 201, response.text
        assert "outsideServiceArea" not in mock_db.session.create.await_args.kwargs["data"]
        assert response.json()["outsideServiceArea"] is False

    def test_the_created_response_carries_the_flag(self, patient_client, mock_db):
        _outside(mock_db)
        # `_enrich_session` writes into the object's __dict__, so copy it.
        mock_db.session.create.return_value = SimpleNamespace(
            **{**vars(MOCK_SESSION), "outsideServiceArea": True}
        )

        response = patient_client.post(
            "/api/v1/sessions", json={**BOOKING, "allowOutsideArea": True}
        )

        assert response.status_code == 201, response.text
        assert response.json()["outsideServiceArea"] is True

    def test_a_baneshwor_kathmandu_patient_books_a_kathmandu_therapist(
        self, patient_client, mock_db
    ):
        _outside(mock_db)
        mock_db.therapist.find_unique.return_value = _therapist(city="Kathmandu")
        mock_db.patientprofile.find_unique.return_value = SimpleNamespace(
            city="Baneshwor, Kathmandu"
        )

        response = patient_client.post("/api/v1/sessions", json=BOOKING)

        assert response.status_code == 201, response.text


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
        far = self._row(id="far", **BIRATNAGAR, serviceRadiusKm=10, city="Biratnagar")
        self._listed(mock_db, near, far)

        items = client.get(
            "/api/v1/therapists", params={"lat": 27.6915, "lng": 85.342}
        ).json()["therapists"]

        assert [i["id"] for i in items] == ["near", "far"]  # order unchanged
        assert items[0]["covers"] is True
        assert 2 < items[0]["distanceKm"] < 5
        assert items[1]["covers"] is False
        assert items[1]["distanceKm"] > 100

    def test_a_therapist_without_coordinates_is_judged_by_city_and_region(self, client, mock_db):
        self._listed(mock_db, self._row(city="Kathmandu"), self._row(id="t2", city=""))

        items = client.get(
            "/api/v1/therapists", params={"lat": 27.6915, "lng": 85.342}
        ).json()["therapists"]

        # A valley pin and a valley city: covered, with no distance to show.
        assert items[0]["covers"] is True
        assert items[0]["distanceKm"] is None
        # Nothing to compare against at all: unknown.
        assert items[1]["covers"] is None
        assert items[1]["distanceKm"] is None

    def test_patient_city_alone_gives_covers_and_no_distance(self, client, mock_db):
        same = self._row(id="same", city="Kathmandu")
        valley = self._row(id="valley", city="Lalitpur")
        far = self._row(id="far", city="Biratnagar")
        nowhere = self._row(id="nowhere", city="")
        self._listed(mock_db, same, valley, far, nowhere)

        items = client.get(
            "/api/v1/therapists", params={"patientCity": "Baneshwor, Kathmandu"}
        ).json()["therapists"]

        assert [i["covers"] for i in items] == [True, True, False, None]
        assert all(i["distanceKm"] is None for i in items)

    def test_a_saved_radius_decides_for_a_listed_therapist_with_a_pin(self, client, mock_db):
        # SCRUM-151: far by distance and same city by name is now "does not
        # cover" for a therapist who saved a base point and radius.
        row = self._row(id="a", city="Kathmandu", **BIRATNAGAR, serviceRadiusKm=5)
        self._listed(mock_db, row)

        item = client.get(
            "/api/v1/therapists",
            params={"lat": 27.6915, "lng": 85.342, "patientCity": "Kathmandu"},
        ).json()["therapists"][0]

        assert item["covers"] is False
        assert item["distanceKm"] > 100

    def test_without_a_saved_radius_the_city_still_covers_in_the_listing(self, client, mock_db):
        row = self._row(id="a", city="Kathmandu", **BIRATNAGAR, serviceRadiusKm=None)
        self._listed(mock_db, row)

        item = client.get(
            "/api/v1/therapists",
            params={"lat": 27.6915, "lng": 85.342, "patientCity": "Kathmandu"},
        ).json()["therapists"][0]

        assert item["covers"] is True

    def test_the_listed_distance_is_rounded_to_half_a_kilometre(self, client, mock_db):
        self._listed(mock_db, self._row(id="a", **THAMEL, serviceRadiusKm=10))

        item = client.get(
            "/api/v1/therapists",
            params={"lat": BANESHWOR["latitude"], "lng": BANESHWOR["longitude"]},
        ).json()["therapists"][0]

        assert item["distanceKm"] * 2 == int(item["distanceKm"] * 2)

    def test_patient_city_reads_the_admin_links_once_for_the_page(self, client, mock_db):
        linked = self._row(id="linked", city="Biratnagar")
        other = self._row(id="other", city="Biratnagar")
        self._listed(mock_db, linked, other)
        mock_db.therapistservicearea.find_many.return_value = [
            SimpleNamespace(
                therapistId="linked",
                serviceArea=SimpleNamespace(name="Pokhara", status="Active"),
            )
        ]

        items = client.get(
            "/api/v1/therapists", params={"patientCity": "Pokhara"}
        ).json()["therapists"]

        assert [i["covers"] for i in items] == [True, False]
        mock_db.therapistservicearea.find_many.assert_awaited_once()

    def test_a_blank_patient_city_leaves_covers_null(self, client, mock_db):
        self._listed(mock_db, self._row(city="Kathmandu"))

        item = client.get(
            "/api/v1/therapists", params={"patientCity": "  "}
        ).json()["therapists"][0]

        assert item["covers"] is None

    def test_half_a_point_is_a_422(self, client, mock_db):
        response = client.get("/api/v1/therapists", params={"lat": 27.7})
        assert response.status_code == 422

    def test_a_point_outside_nepal_is_a_422(self, client, mock_db):
        response = client.get("/api/v1/therapists", params={"lat": 0, "lng": 0})
        assert response.status_code == 422


class TestPlaceText:
    @pytest.mark.parametrize(
        "text, parts",
        [
            ("Baneshwor, Kathmandu", ["baneshwor", "kathmandu"]),
            ("  KATHMANDU,  Nepal ", ["kathmandu"]),
            ("Kathmandu Metropolitan City", ["kathmandu"]),
            ("Lalitpur Sub-Metropolitan City, Bagmati Province", ["lalitpur"]),
            ("Kathmandu Valley", ["kathmandu"]),
            ("Patan - Lalitpur", ["patan", "lalitpur"]),
            ("Kalanki / Kathmandu.", ["kalanki", "kathmandu"]),
            ("Madhyapur Thimi", ["madhyapur thimi"]),
            ("", []),
            ("Nepal", []),
            (None, []),
            (12, []),
        ],
    )
    def test_parts(self, text, parts):
        assert sac.place_parts(text) == parts

    @pytest.mark.parametrize(
        "text, parts",
        [
            # No commas: the words are scanned for known places.
            ("Baneshwor Kathmandu", ["baneshwor kathmandu", "kathmandu"]),
            ("Kathmandu Baneshwor", ["kathmandu baneshwor", "kathmandu"]),
            ("Koteshwor Lalitpur", ["koteshwor lalitpur", "lalitpur"]),
            ("House 12 Madhyapur Thimi Bhaktapur", ["house 12 madhyapur thimi bhaktapur", "madhyapur thimi", "bhaktapur"]),
            ("Lakeside Pokhara", ["lakeside pokhara", "pokhara"]),
            # Whole words only.
            ("Kathmanduville", ["kathmanduville"]),
            ("Ktm123", ["ktm123"]),
            # Two regions in one text says nothing: no place is added.
            ("Kathmandu Pokhara Highway", ["kathmandu pokhara highway"]),
            ("Pokhara Chitwan Road", ["pokhara chitwan road"]),
            # A comma part that is already a known place skips the scan.
            ("Kathmandu Pokhara Highway, Kathmandu", ["kathmandu pokhara highway", "kathmandu"]),
        ],
    )
    def test_words_are_scanned_only_when_no_comma_part_is_a_known_place(self, text, parts):
        assert sac.place_parts(text) == parts

    def test_a_spaced_address_matches_through_the_valley_rule(self):
        patient = sac.place_parts("Baneshwor Kathmandu")
        assert sac.places_match(patient, sac.place_parts("Lalitpur"))
        assert sac.places_match(patient, sac.place_parts("Kathmandu"))
        assert not sac.places_match(patient, sac.place_parts("Pokhara"))
        # The mixed text is ambiguous, so it matches neither side by itself.
        mixed = sac.place_parts("Kathmandu Pokhara Highway")
        assert not sac.places_match(mixed, sac.place_parts("Kathmandu"))
        assert not sac.places_match(mixed, sac.place_parts("Pokhara"))

    def test_the_valley_is_one_region_and_nothing_else_is_invented(self):
        assert sac.places_match(["bhaktapur"], ["lalitpur"])
        assert sac.places_match(["baneshwor", "ktm"], ["kathmandu"])
        assert not sac.places_match(["pokhara"], ["lalitpur"])
        assert not sac.places_match(["biratnagar"], ["kathmandu"])
        assert sac.places_match(["pokhara"], ["pokhara"])
        # A neighbourhood alone is not a place we know.
        assert not sac.places_match(["baneshwor"], ["kathmandu"])


class TestPointRegion:
    def test_valley_points_and_others(self):
        assert sac.point_regions(27.7172, 85.3240) == {"valley"}  # Kathmandu
        assert sac.point_regions(27.6710, 85.4298) == {"valley"}  # Bhaktapur
        assert sac.point_regions(27.6588, 85.3247) == {"valley"}  # Lalitpur
        assert sac.point_regions(28.2096, 83.9856) == set()  # Pokhara
        assert sac.point_regions(27.6192, 85.5388) == set()  # Dhulikhel
        assert sac.point_regions(None, None) == set()

    def test_a_valley_pin_covers_a_valley_city_therapist_with_no_coordinates(self):
        t = SimpleNamespace(city="Kathmandu", latitude=None, longitude=None, serviceRadiusKm=None)
        covers, _ = sac.coverage_decision(t, patient_places=(), lat=27.6710, lng=85.4298)
        assert covers is True

    def test_a_valley_pin_does_not_cover_a_far_city_therapist(self):
        t = SimpleNamespace(city="Biratnagar", latitude=None, longitude=None, serviceRadiusKm=None)
        covers, _ = sac.coverage_decision(t, patient_places=(), lat=27.6710, lng=85.4298)
        assert covers is False


class TestPackageScheduling:
    """Package visits go through `create_session`, so they get the same rule."""

    SCHEDULE = {
        "startDate": "2099-07-01",
        "weekdays": ["Wed"],
        "time": "10:00",
        "address": "Kathmandu",
    }

    @staticmethod
    def _purchase(**fields):
        base = dict(
            id="pp-1", userId="patient-1", status="ACTIVE", weeks=1,
            sessionsPerWeek=1, sessionsTotal=1, price=1500.0, sessions=[],
        )
        return SimpleNamespace(**{**base, **fields})

    async def test_the_flag_reaches_create_session(self, monkeypatch):
        from datetime import date

        from app.services import package_purchase as pp

        created = AsyncMock(return_value={"id": "s1"})
        monkeypatch.setattr(pp, "create_session", created)
        monkeypatch.setattr(pp, "is_eligible_therapist", AsyncMock(return_value=True))
        monkeypatch.setattr(pp, "open_times", AsyncMock(return_value=["10:00"]))
        db = SimpleNamespace(packagepurchase=SimpleNamespace(update=AsyncMock()))

        for allow in (False, True):
            await pp.schedule_visits(
                db, self._purchase(), therapist_id="t1", start=date(2099, 7, 1),
                weekdays=["Wed"], time="10:00", address="Kathmandu", landmark=None,
                health_condition=None, allow_outside_area=allow,
            )
            assert created.await_args.args[1]["allowOutsideArea"] is allow

    def test_the_schedule_route_is_a_422_with_the_code(self, patient_client, mock_db, monkeypatch):
        from app.services import package_purchase as pp

        monkeypatch.setattr(
            pp, "schedule_visits", AsyncMock(side_effect=ServiceAreaError())
        )
        mock_db.packagepurchase.find_unique.return_value = self._purchase()

        response = patient_client.post(
            "/api/v1/packages/me/purchases/pp-1/schedule", json=self.SCHEDULE
        )

        assert response.status_code == 422, response.text
        assert response.json()["detail"] == {
            "code": OUTSIDE_AREA_CODE, "message": OUTSIDE_AREA_MESSAGE,
        }

    def test_the_schedule_route_forwards_allow_outside_area(
        self, patient_client, mock_db, monkeypatch
    ):
        from app.services import package_purchase as pp

        schedule = AsyncMock(side_effect=ServiceAreaError())
        monkeypatch.setattr(pp, "schedule_visits", schedule)
        mock_db.packagepurchase.find_unique.return_value = self._purchase()

        patient_client.post(
            "/api/v1/packages/me/purchases/pp-1/schedule",
            json={**self.SCHEDULE, "allowOutsideArea": True},
        )

        assert schedule.await_args.kwargs["allow_outside_area"] is True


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

    @pytest.mark.parametrize("fields", [{"latitude": 27.7}, {"longitude": 85.3}])
    def test_one_coordinate_alone_is_refused(self, model, fields):
        with pytest.raises(ValidationError, match="sent together"):
            model(**fields)
