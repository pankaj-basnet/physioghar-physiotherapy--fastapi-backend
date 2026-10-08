"""The coverage map: clinics carry their point, therapists never do."""

from types import SimpleNamespace


def test_clinics_carry_their_point_and_therapists_do_not(client, mock_db):
    therapist = SimpleNamespace(
        id="therapist-1", name="Dr. Anil", specialty="Sports", city="Kathmandu",
        price=1500.0, listingType="BOOKABLE", serviceRadiusKm=10, clinic=None,
        latitude=27.7, longitude=85.33, mediaUrls=None,
    )
    pinned = SimpleNamespace(
        id="clinic-1", name="Hamro Physio Clinic", area="Maharajgunj",
        city="Kathmandu", address="Maharajgunj", hours="", latitude=27.7369,
        longitude=85.3301,
    )
    unpinned = SimpleNamespace(
        id="clinic-2", name="Unmapped", area="", city="", address="", hours="",
        latitude=None, longitude=None,
    )
    mock_db.therapist.find_many.return_value = [therapist]
    mock_db.clinic.find_many.return_value = [pinned, unpinned]

    body = client.get("/api/v1/coverage/therapists").json()

    by_id = {c["id"]: c for c in body["clinics"]}
    assert (by_id["clinic-1"]["latitude"], by_id["clinic-1"]["longitude"]) == (27.7369, 85.3301)
    assert by_id["clinic-2"]["latitude"] is None
    # A therapist's own point is often their home: it stays on the server.
    assert "latitude" not in body["therapists"][0]
    assert "longitude" not in body["therapists"][0]
