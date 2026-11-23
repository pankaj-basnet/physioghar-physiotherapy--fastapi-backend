"""SCRUM-151: service area (base location + radius) for therapists.

``GET/PUT /therapists/me/service-area``, ``GET /places/search``, the label in the
profile payloads, and the public therapist response without the exact point.
"""

from datetime import datetime
from types import SimpleNamespace

import pytest

from .conftest import MOCK_THERAPIST_USER

PULCHOWK = (27.6790, 85.3180)
NOW = datetime(2024, 1, 1)


def row(**over):
    base = dict(
        id="t1", userId=MOCK_THERAPIST_USER.id, name="Dr. Anil", specialty="Sports",
        city="Lalitpur", gender="Male", rating=4.5, reviews=3, price=1500.0,
        experience=5, bio="Bio", mediaUrls=None, licenseNumber="NMC-1", listingType="BOOKABLE", clinic=None,
        clinicId=None, latitude=None, longitude=None, serviceRadiusKm=None,
        baseLocationLabel=None, createdAt=NOW, updatedAt=NOW,
    )
    return SimpleNamespace(**{**base, **over})


def saved(radius=3, label="Pulchowk, Lalitpur", point=PULCHOWK):
    return row(
        latitude=point[0], longitude=point[1], serviceRadiusKm=radius,
        baseLocationLabel=label,
    )


def body(**over):
    return {
        "latitude": PULCHOWK[0], "longitude": PULCHOWK[1], "serviceRadiusKm": 3,
        "baseLocationLabel": "Pulchowk, Lalitpur", **over,
    }


URL = "/api/v1/therapists/me/service-area"


class TestGet:
    def test_nothing_saved_yet(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = row()

        response = therapist_client.get(URL)

        assert response.status_code == 200
        assert response.json() == {
            "baseLocation": None, "serviceRadiusKm": None, "areas": [], "areasCovered": 0,
        }

    def test_a_saved_area_lists_the_places_in_range_nearest_first(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = saved(radius=3)

        data = therapist_client.get(URL).json()

        assert data["baseLocation"] == {
            "label": "Pulchowk, Lalitpur", "latitude": PULCHOWK[0], "longitude": PULCHOWK[1],
        }
        assert data["serviceRadiusKm"] == 3
        distances = [a["distanceKm"] for a in data["areas"]]
        assert distances == sorted(distances)
        assert all(d <= 3 for d in distances)
        names = [a["name"] for a in data["areas"]]
        assert {"Kupondole", "Jawalakhel", "Patan", "Jhamsikhel", "Lagankhel", "Sanepa"} <= set(names)
        assert "Pulchowk" not in names  # the base itself is not an area in range
        assert {"name", "city", "distanceKm", "latitude", "longitude"} == set(data["areas"][0])
        kupondole = next(a for a in data["areas"] if a["name"] == "Kupondole")
        assert (kupondole["latitude"], kupondole["longitude"]) == (27.6865, 85.317)

    def test_the_count_is_the_length_of_the_list(self, therapist_client, mock_db):
        for radius in (1, 3, 10):
            mock_db.therapist.find_unique.return_value = saved(radius=radius)
            data = therapist_client.get(URL).json()
            assert data["areasCovered"] == len(data["areas"]) > 0

    def test_a_bigger_radius_lists_more_places(self, therapist_client, mock_db):
        counts = []
        for radius in (1, 3, 10):
            mock_db.therapist.find_unique.return_value = saved(radius=radius)
            counts.append(therapist_client.get(URL).json()["areasCovered"])
        assert counts == sorted(counts) and len(set(counts)) == 3

    def test_a_point_set_before_labels_existed_has_a_null_label(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = saved(label=None)

        data = therapist_client.get(URL).json()

        assert data["baseLocation"]["label"] is None
        assert data["areasCovered"] > 0

    def test_a_point_without_a_radius_uses_the_default_radius_for_the_list(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = saved(radius=None)

        data = therapist_client.get(URL).json()

        assert data["serviceRadiusKm"] is None
        assert max(a["distanceKm"] for a in data["areas"]) > 10

    def test_a_point_outside_the_valley_has_no_named_areas(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = saved(
            label="Pokhara", point=(28.2096, 83.9856)
        )

        data = therapist_client.get(URL).json()

        assert data["baseLocation"]["label"] == "Pokhara"
        assert data["areas"] == [] and data["areasCovered"] == 0

    def test_a_therapist_without_a_profile_row_is_404(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = None
        assert therapist_client.get(URL).status_code == 404

    def test_a_patient_is_403(self, patient_client, mock_db):
        assert patient_client.get(URL).status_code == 403
        mock_db.therapist.find_unique.assert_not_awaited()

    def test_an_admin_is_403(self, admin_client, mock_db):
        assert admin_client.get(URL).status_code == 403

    def test_signed_out_is_refused(self, client):
        assert client.get(URL).status_code in (401, 403)


class TestPut:
    def test_round_trip_writes_all_four_fields_in_one_update(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = row()
        mock_db.therapist.update.return_value = saved(radius=3)

        response = therapist_client.put(URL, json=body())

        assert response.status_code == 200, response.text
        mock_db.therapist.update.assert_awaited_once()
        call = mock_db.therapist.update.await_args.kwargs
        assert call["where"] == {"userId": MOCK_THERAPIST_USER.id}
        assert call["data"] == {
            "latitude": PULCHOWK[0], "longitude": PULCHOWK[1], "serviceRadiusKm": 3,
            "baseLocationLabel": "Pulchowk, Lalitpur",
        }
        data = response.json()
        assert data["baseLocation"]["label"] == "Pulchowk, Lalitpur"
        assert data["serviceRadiusKm"] == 3
        assert data["areasCovered"] == len(data["areas"])

    def test_the_response_equals_a_following_get(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = saved()
        mock_db.therapist.update.return_value = saved()

        put = therapist_client.put(URL, json=body()).json()
        get = therapist_client.get(URL).json()

        assert put == get

    def test_the_label_is_trimmed_and_whitespace_collapsed(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = row()
        mock_db.therapist.update.return_value = saved()

        therapist_client.put(URL, json=body(baseLocationLabel="  Pulchowk,   \t Lalitpur \n"))

        sent = mock_db.therapist.update.await_args.kwargs["data"]
        assert sent["baseLocationLabel"] == "Pulchowk, Lalitpur"

    @pytest.mark.parametrize("label", ["", "   ", "\n\t"])
    def test_a_blank_label_is_422(self, therapist_client, mock_db, label):
        response = therapist_client.put(URL, json=body(baseLocationLabel=label))
        assert response.status_code == 422
        mock_db.therapist.update.assert_not_awaited()

    def test_the_label_limit_is_80_characters(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = row()
        mock_db.therapist.update.return_value = saved()

        assert therapist_client.put(URL, json=body(baseLocationLabel="a" * 80)).status_code == 200
        too_long = therapist_client.put(URL, json=body(baseLocationLabel="a" * 81))
        assert too_long.status_code == 422

    @pytest.mark.parametrize("radius", [0, -1, 101, 5000])
    def test_a_radius_outside_1_to_100_is_422(self, therapist_client, mock_db, radius):
        response = therapist_client.put(URL, json=body(serviceRadiusKm=radius))
        assert response.status_code == 422
        mock_db.therapist.update.assert_not_awaited()

    @pytest.mark.parametrize("radius", [1, 100])
    def test_the_radius_limits_are_inclusive(self, therapist_client, mock_db, radius):
        mock_db.therapist.find_unique.return_value = row()
        mock_db.therapist.update.return_value = saved(radius=radius)
        assert therapist_client.put(URL, json=body(serviceRadiusKm=radius)).status_code == 200

    @pytest.mark.parametrize(
        "lat, lng", [(0, 0), (85.3, 27.7), (28.6139, 77.2090), (91, 85.3)]
    )
    def test_a_point_outside_nepal_is_422(self, therapist_client, mock_db, lat, lng):
        response = therapist_client.put(URL, json=body(latitude=lat, longitude=lng))
        assert response.status_code == 422
        assert "Nepal" in response.text
        mock_db.therapist.update.assert_not_awaited()

    @pytest.mark.parametrize("missing", ["latitude", "longitude", "serviceRadiusKm", "baseLocationLabel"])
    def test_every_field_is_required(self, therapist_client, mock_db, missing):
        payload = body()
        del payload[missing]

        response = therapist_client.put(URL, json=payload)

        assert response.status_code == 422
        mock_db.therapist.update.assert_not_awaited()

    def test_a_fractional_radius_is_422(self, therapist_client, mock_db):
        assert therapist_client.put(URL, json=body(serviceRadiusKm=2.5)).status_code == 422

    def test_a_patient_cannot_save_an_area(self, patient_client, mock_db):
        response = patient_client.put(URL, json=body())
        assert response.status_code == 403
        mock_db.therapist.update.assert_not_awaited()

    def test_a_therapist_without_a_profile_row_is_404_and_writes_nothing(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = None

        assert therapist_client.put(URL, json=body()).status_code == 404
        mock_db.therapist.update.assert_not_awaited()

    def test_it_writes_only_the_signed_in_therapists_row(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = row()
        mock_db.therapist.update.return_value = saved()

        therapist_client.put(URL, json={**body(), "userId": "someone-else", "id": "t9"})

        call = mock_db.therapist.update.await_args.kwargs
        assert call["where"] == {"userId": MOCK_THERAPIST_USER.id}
        assert set(call["data"]) == {
            "latitude", "longitude", "serviceRadiusKm", "baseLocationLabel",
        }


class TestPlacesSearch:
    URL = "/api/v1/places/search"

    def test_a_patient_or_therapist_can_search(self, patient_client, therapist_client):
        for c in (patient_client, therapist_client):
            response = c.get(self.URL, params={"q": "pulchowk"})
            assert response.status_code == 200
            assert response.json()["items"][0] == {
                "name": "Pulchowk", "city": "Lalitpur", "latitude": 27.679,
                "longitude": 85.318, "distanceKm": None,
            }

    def test_signed_out_is_refused(self, client):
        assert client.get(self.URL, params={"q": "pulchowk"}).status_code in (401, 403)

    def test_no_match_is_an_empty_list(self, therapist_client):
        response = therapist_client.get(self.URL, params={"q": "Atlantis"})
        assert response.status_code == 200
        assert response.json() == {"items": []}

    def test_empty_search_without_a_point_lists_the_well_known_places(self, therapist_client):
        items = therapist_client.get(self.URL).json()["items"]
        assert [i["name"] for i in items][:3] == ["Pulchowk", "Jawalakhel", "Kupondole"]
        assert all(i["distanceKm"] is None for i in items)

    def test_empty_search_with_a_point_lists_the_nearest_with_distances(self, therapist_client):
        items = therapist_client.get(
            self.URL, params={"lat": PULCHOWK[0], "lng": PULCHOWK[1], "limit": 4}
        ).json()["items"]
        assert len(items) == 4
        assert items[0]["name"] == "Pulchowk" and items[0]["distanceKm"] == 0.0
        distances = [i["distanceKm"] for i in items]
        assert distances == sorted(distances)

    def test_the_limit_is_capped_at_20(self, therapist_client):
        assert therapist_client.get(self.URL, params={"limit": 21}).status_code == 422
        assert therapist_client.get(self.URL, params={"limit": 0}).status_code == 422
        assert len(therapist_client.get(self.URL, params={"q": "a", "limit": 20}).json()["items"]) == 20

    def test_a_long_query_is_422(self, therapist_client):
        assert therapist_client.get(self.URL, params={"q": "x" * 81}).status_code == 422

    def test_half_a_point_is_422(self, therapist_client):
        assert therapist_client.get(self.URL, params={"lat": 27.7}).status_code == 422
        assert therapist_client.get(self.URL, params={"lng": 85.3}).status_code == 422

    def test_a_point_outside_nepal_is_422(self, therapist_client):
        response = therapist_client.get(self.URL, params={"lat": 0, "lng": 0})
        assert response.status_code == 422
        assert "Nepal" in response.text


class TestInRange:
    URL = "/api/v1/places/in-range"

    def _get(self, client, **over):
        params = {"lat": PULCHOWK[0], "lng": PULCHOWK[1], "radiusKm": 3, **over}
        return client.get(self.URL, params=params)

    def test_it_is_the_list_the_saved_area_shows(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = saved(radius=3)

        preview = self._get(therapist_client).json()
        stored = therapist_client.get(URL).json()

        assert preview["areas"] == stored["areas"]
        assert preview["areasCovered"] == stored["areasCovered"] == len(preview["areas"])

    def test_narrowing_a_wider_list_gives_the_narrower_list(self, therapist_client):
        wide = self._get(therapist_client, radiusKm=10).json()["areas"]
        for radius in (1, 2, 3, 5):
            narrow = self._get(therapist_client, radiusKm=radius).json()["areas"]
            assert narrow == [a for a in wide if a["distanceKm"] <= radius]

    def test_a_patient_can_ask_too(self, patient_client):
        assert self._get(patient_client).status_code == 200

    def test_signed_out_is_refused(self, client):
        assert self._get(client).status_code in (401, 403)

    @pytest.mark.parametrize("radius", [0, 101])
    def test_the_radius_is_1_to_100(self, therapist_client, radius):
        assert self._get(therapist_client, radiusKm=radius).status_code == 422

    def test_every_parameter_is_required(self, therapist_client):
        for missing in ("lat", "lng", "radiusKm"):
            params = {"lat": PULCHOWK[0], "lng": PULCHOWK[1], "radiusKm": 3}
            del params[missing]
            assert therapist_client.get(self.URL, params=params).status_code == 422

    def test_a_point_outside_nepal_is_422(self, therapist_client):
        response = self._get(therapist_client, lat=0, lng=0)
        assert response.status_code == 422 and "Nepal" in response.text


class TestProfilePayloads:
    def test_the_profile_carries_the_label(self, therapist_client, mock_db):
        mock_db.user.find_unique.return_value = MOCK_THERAPIST_USER
        mock_db.therapist.find_unique.return_value = saved()
        mock_db.verification.find_many.return_value = []

        data = therapist_client.get("/api/v1/therapists/me/profile").json()

        assert data["baseLocationLabel"] == "Pulchowk, Lalitpur"
        assert (data["latitude"], data["longitude"], data["serviceRadiusKm"]) == (*PULCHOWK, 3)

    def test_the_owner_payload_keeps_the_point_and_has_the_label(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = saved()

        data = therapist_client.get("/api/v1/therapists/me").json()

        assert (data["latitude"], data["longitude"]) == PULCHOWK
        assert data["baseLocationLabel"] == "Pulchowk, Lalitpur"
        assert data["serviceRadiusKm"] == 3

    def _profile_update(self, therapist_client, mock_db, existing, payload):
        mock_db.user.find_unique.return_value = MOCK_THERAPIST_USER
        mock_db.therapist.find_unique.return_value = existing
        mock_db.verification.find_many.return_value = []
        return therapist_client.put("/api/v1/therapists/me/profile", json=payload)

    def test_moving_the_point_through_the_profile_clears_the_stale_label(self, therapist_client, mock_db):
        response = self._profile_update(
            therapist_client, mock_db, saved(),
            {"latitude": 27.70, "longitude": 85.31},
        )

        assert response.status_code == 200, response.text
        sent = mock_db.therapist.update.await_args.kwargs["data"]
        assert sent["latitude"] == 27.70 and sent["baseLocationLabel"] is None

    def test_sending_the_same_point_back_keeps_the_label(self, therapist_client, mock_db):
        response = self._profile_update(
            therapist_client, mock_db, saved(),
            {"latitude": PULCHOWK[0], "longitude": PULCHOWK[1], "bio": "New bio"},
        )

        assert response.status_code == 200, response.text
        assert "baseLocationLabel" not in mock_db.therapist.update.await_args.kwargs["data"]

    def test_a_profile_edit_without_a_point_keeps_the_label(self, therapist_client, mock_db):
        self._profile_update(therapist_client, mock_db, saved(), {"bio": "New bio"})

        assert "baseLocationLabel" not in mock_db.therapist.update.await_args.kwargs["data"]

    @pytest.mark.parametrize("fields", [{"latitude": 27.7}, {"longitude": 85.3}])
    def test_one_coordinate_through_the_profile_is_422(self, therapist_client, mock_db, fields):
        response = self._profile_update(therapist_client, mock_db, row(), fields)

        assert response.status_code == 422
        mock_db.therapist.update.assert_not_awaited()

    def test_one_coordinate_through_the_admin_route_is_422(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = row()

        response = therapist_client.put("/api/v1/therapists/t1", json={"latitude": 27.7})

        assert response.status_code == 422

    def test_moving_the_point_through_the_admin_route_clears_the_label(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = saved()
        mock_db.therapist.update.return_value = saved()

        therapist_client.put(
            "/api/v1/therapists/t1", json={"latitude": 27.70, "longitude": 85.31}
        )

        sent = mock_db.therapist.update.await_args.kwargs["data"]
        assert sent["baseLocationLabel"] is None


class TestPublicResponsesHideThePoint:
    def _listed(self, mock_db, *rows):
        mock_db.therapist.find_many.return_value = list(rows)
        mock_db.therapist.count.return_value = len(rows)

    def test_the_list_has_the_area_and_radius_but_no_coordinates(self, client, mock_db):
        self._listed(mock_db, saved())

        item = client.get("/api/v1/therapists").json()["therapists"][0]

        assert "latitude" not in item and "longitude" not in item
        assert item["baseLocationLabel"] == "Pulchowk, Lalitpur"
        assert item["serviceRadiusKm"] == 3

    def test_the_profile_by_id_has_no_coordinates(self, client, mock_db):
        mock_db.therapist.find_unique.return_value = saved()
        mock_db.user.find_unique.return_value = MOCK_THERAPIST_USER

        data = client.get("/api/v1/therapists/t1").json()

        assert "latitude" not in data and "longitude" not in data
        assert data["baseLocationLabel"] == "Pulchowk, Lalitpur"

    def test_the_admin_route_response_has_no_coordinates(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = saved()
        mock_db.therapist.update.return_value = saved()

        data = therapist_client.put("/api/v1/therapists/t1", json={"bio": "x"}).json()

        assert "latitude" not in data and "longitude" not in data

    def test_the_distance_to_a_patient_point_is_rounded_to_half_a_kilometre(self, client, mock_db):
        self._listed(mock_db, saved())

        item = client.get(
            "/api/v1/therapists", params={"lat": 27.7154, "lng": 85.3123}
        ).json()["therapists"][0]

        assert item["distanceKm"] * 2 == int(item["distanceKm"] * 2)
        assert 3 <= item["distanceKm"] <= 5

    def test_the_covers_flag_follows_the_saved_radius(self, client, mock_db):
        self._listed(mock_db, saved(radius=3))

        near = client.get("/api/v1/therapists", params={"lat": 27.6865, "lng": 85.3170})
        far = client.get("/api/v1/therapists", params={"lat": 27.7154, "lng": 85.3123})

        assert near.json()["therapists"][0]["covers"] is True
        assert far.json()["therapists"][0]["covers"] is False


class TestCoverageMap:
    def _therapist(self, **over):
        base = dict(
            id="t1", name="Dr. Anil", specialty="Sports", city="Lalitpur", price=1500.0,
            listingType="BOOKABLE", clinic=None, mediaUrls=None, latitude=PULCHOWK[0],
            longitude=PULCHOWK[1], serviceRadiusKm=3,
        )
        return SimpleNamespace(**{**base, **over})

    def _map(self, client, mock_db, therapist, area_point):
        mock_db.therapist.find_many.return_value = [therapist]
        mock_db.clinic.find_many.return_value = []
        mock_db.therapistservicearea.find_many.return_value = []
        mock_db.servicearea.find_unique.return_value = SimpleNamespace(
            id="a1", name="Bhaktapur", localities=[], latitude=area_point[0],
            longitude=area_point[1],
        )
        return client.get("/api/v1/coverage/therapists", params={"areaId": "a1"}).json()

    def test_the_map_decides_like_booking_for_a_saved_radius(self, client, mock_db):
        # An area 12 km away, same valley: a 3 km therapist does not cover it.
        data = self._map(client, mock_db, self._therapist(), (27.6722, 85.4278))

        assert data["therapists"][0]["covers"] is False
        assert data["coveringCount"] == 0

    def test_a_therapist_without_a_saved_radius_still_covers_a_valley_area(self, client, mock_db):
        data = self._map(
            client, mock_db, self._therapist(serviceRadiusKm=None), (27.6722, 85.4278)
        )

        assert data["therapists"][0]["covers"] is True

    def test_the_distance_on_the_map_is_rounded_to_half_a_kilometre(self, client, mock_db):
        data = self._map(client, mock_db, self._therapist(), (27.7154, 85.3123))

        d = data["therapists"][0]["distanceKm"]
        assert d * 2 == int(d * 2)
