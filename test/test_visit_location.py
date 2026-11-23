"""A home visit's pinned point and landmark.

The point is what a therapist navigates to, so it has to be whole (both
coordinates or neither), plausibly in Nepal, stored only for a home visit, and
shown only while the session is a real booking -- the same rule as the
patient's photo.
"""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.models.visit_location import VisitLocation, in_nepal
from app.services.session import _enrich_session

from .conftest import MOCK_PATIENT, MOCK_PAYMENT, MOCK_SESSION, MOCK_THERAPIST_PROFILE

BANESHWOR = {"latitude": 27.6915, "longitude": 85.3420}

BOOKING = {
    "therapistId": "therapist-1",
    "date": "2099-07-01T10:00:00",
    "time": "10:00",
    "type": "HOME_VISIT",
    "address": "House 12, Baneshwor, Kathmandu",
    "fee": 1500.0,
}


def _created_with(mock_db) -> dict:
    return mock_db.session.create.await_args.kwargs["data"]


class TestValidation:
    def test_point_and_landmark_are_optional(self):
        loc = VisitLocation()
        assert (loc.latitude, loc.longitude, loc.landmark) == (None, None, None)

    def test_a_point_in_kathmandu_is_accepted(self):
        loc = VisitLocation(**BANESHWOR, landmark="  Blue gate, opposite the temple ")
        assert loc.latitude == 27.6915
        assert loc.landmark == "Blue gate, opposite the temple"

    def test_a_blank_landmark_is_none(self):
        assert VisitLocation(landmark="   ").landmark is None

    @pytest.mark.parametrize(
        "fields",
        [{"latitude": 27.7}, {"longitude": 85.3}],
    )
    def test_half_a_point_is_refused(self, fields):
        with pytest.raises(ValidationError, match="together"):
            VisitLocation(**fields)

    @pytest.mark.parametrize(
        "lat, lng",
        [
            (0.0, 0.0),  # a failed fix
            (85.342, 27.6915),  # swapped
            (28.6139, 77.2090),  # Delhi
        ],
    )
    def test_a_point_outside_nepal_is_refused(self, lat, lng):
        with pytest.raises(ValidationError, match="Nepal"):
            VisitLocation(latitude=lat, longitude=lng)

    def test_the_box_covers_both_ends_of_the_country(self):
        assert in_nepal(29.30, 80.59)  # Mahendranagar, far west
        assert in_nepal(26.66, 87.99)  # Kakarbhitta, far east


class TestBookingStoresIt:
    def test_post_sessions_stores_the_point_for_a_home_visit(
        self, patient_client, mock_db
    ):
        mock_db.session.count.return_value = 0
        mock_db.session.create.return_value = MOCK_SESSION

        response = patient_client.post(
            "/api/v1/sessions",
            json={**BOOKING, **BANESHWOR, "landmark": "Blue gate"},
        )

        assert response.status_code == 201
        data = _created_with(mock_db)
        assert data["latitude"] == 27.6915
        assert data["longitude"] == 85.3420
        assert data["landmark"] == "Blue gate"

    def test_a_clinic_visit_drops_it(self, patient_client, mock_db):
        # A clinic booking needs a therapist whose work mode offers the clinic.
        mock_db.therapist.find_unique.return_value.workMode = "BOTH"
        mock_db.session.count.return_value = 0
        mock_db.session.create.return_value = MOCK_SESSION

        patient_client.post(
            "/api/v1/sessions",
            json={**BOOKING, "type": "CLINIC", **BANESHWOR, "landmark": "Blue gate"},
        )

        data = _created_with(mock_db)
        assert "latitude" not in data
        assert "landmark" not in data

    def test_a_typed_address_alone_still_books(self, patient_client, mock_db):
        mock_db.session.count.return_value = 0
        mock_db.session.create.return_value = MOCK_SESSION

        response = patient_client.post("/api/v1/sessions", json=BOOKING)

        assert response.status_code == 201
        assert "latitude" not in _created_with(mock_db)

    def test_a_point_outside_nepal_is_a_422(self, patient_client, mock_db):
        response = patient_client.post(
            "/api/v1/sessions",
            json={**BOOKING, "latitude": 0.0, "longitude": 0.0},
        )

        assert response.status_code == 422
        mock_db.session.create.assert_not_awaited()

    def test_payments_process_stores_it_too(self, patient_client, mock_db):
        # The app books through this route, not POST /sessions.
        mock_db.familymember.find_unique.return_value = None
        mock_db.session.count.return_value = 0
        mock_db.session.find_many.return_value = []
        mock_db.session.create.return_value = MOCK_SESSION
        mock_db.payment.create.return_value = MOCK_PAYMENT
        mock_db.payment.find_unique.return_value = MOCK_PAYMENT

        response = patient_client.post(
            "/api/v1/payments/process",
            json={**BOOKING, **BANESHWOR, "landmark": "Blue gate", "paymentMethod": "CASH"},
        )

        assert response.status_code in (200, 201), response.text
        data = _created_with(mock_db)
        assert (data["latitude"], data["longitude"]) == (27.6915, 85.3420)
        assert data["landmark"] == "Blue gate"


class TestWhoSeesIt:
    def _session(self, status: str):
        return SimpleNamespace(
            **{
                **vars(MOCK_SESSION),
                "status": status,
                **BANESHWOR,
                "landmark": "Blue gate",
                "therapist": MOCK_THERAPIST_PROFILE,
                "patient": MOCK_PATIENT,
                "familyMember": None,
                "familyMemberId": None,
            }
        )

    @pytest.mark.parametrize("status", ["SCHEDULED", "IN_PROGRESS", "COMPLETED"])
    def test_a_real_booking_carries_the_point(self, status):
        d = _enrich_session(self._session(status))
        assert (d["latitude"], d["longitude"]) == (27.6915, 85.3420)
        assert d["landmark"] == "Blue gate"

    @pytest.mark.parametrize("status", ["CANCELLED", "PENDING_HOLD"])
    def test_a_cancelled_or_unpaid_one_does_not(self, status):
        d = _enrich_session(self._session(status))
        assert d["latitude"] is None
        assert d["longitude"] is None

    def test_the_therapists_list_returns_it(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_many.return_value = [self._session("SCHEDULED")]
        mock_db.session.count.return_value = 1

        response = therapist_client.get("/api/v1/sessions")

        assert response.status_code == 200
        row = response.json()["sessions"][0]
        assert row["latitude"] == 27.6915
        assert row["landmark"] == "Blue gate"


class TestPastSlots:
    """A time that has already started is neither offered nor bookable.

    Checked against Nepal time whatever the server's zone: slots are stored
    as Nepal wall-clock times, and the container runs in UTC.
    """

    def test_a_past_time_is_refused(self, patient_client, mock_db):
        mock_db.session.count.return_value = 0
        mock_db.session.create.return_value = MOCK_SESSION

        response = patient_client.post(
            "/api/v1/sessions",
            json={**BOOKING, "date": "2020-01-01T00:00:00", "time": "09:00"},
        )

        assert response.status_code == 400
        assert "already passed" in response.json()["detail"]
        mock_db.session.create.assert_not_awaited()

    def test_the_clock_is_nepal_time(self):
        from datetime import datetime, timedelta, timezone

        from app.clock import nepal_now

        utc = datetime.now(timezone.utc).replace(tzinfo=None)
        offset = nepal_now() - utc
        assert abs(offset - timedelta(hours=5, minutes=45)) < timedelta(seconds=5)

    def test_past_and_future_slots(self):
        from app.clock import slot_is_past

        assert slot_is_past("2020-01-01", "09:00")
        assert not slot_is_past("2099-01-01", "09:00")
        assert not slot_is_past("not-a-date", "09:00")
