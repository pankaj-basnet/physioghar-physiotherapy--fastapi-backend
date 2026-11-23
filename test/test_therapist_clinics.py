"""SCRUM-149: therapist-owned clinics (create, edit, delete, owner isolation)."""

import pytest

from .work_fakes import (
    ADMIN,
    CLINIC_BODY,
    OTHER_USER,
    PATIENT,
    USER,
    FakeDb,
    clear_overrides,  # noqa: F401  (fixture)
    clinic_row,
    make_client,
    photo_row,
    therapist_row,
)

pytestmark = pytest.mark.usefixtures("clear_overrides")

URL = "/api/v1/therapists/me/clinics"


def _db(therapist=None, clinics=(), photos=()):
    return FakeDb(
        [therapist or therapist_row(), therapist_row("t-b", "user-b")], clinics, photos
    )


def _two_photos(clinic_id):
    return [photo_row(f"{clinic_id}-1", clinic_id, 0), photo_row(f"{clinic_id}-2", clinic_id, 1)]


# --- create ------------------------------------------------------------------


def test_create_stores_a_paused_clinic_waiting_for_review_owned_by_me():
    db = _db()
    response = make_client(db, USER).post(URL, json=CLINIC_BODY)

    assert response.status_code == 201
    body = response.json()
    assert body["isActive"] is False
    assert body["reviewStatus"] == "PENDING"
    assert body["photoCount"] == 0
    assert body["facilities"] == []
    stored = db.clinic.rows[0]
    assert stored.ownerTherapistId == "t-a"
    assert stored.hours == ""
    assert stored.phone == "01-4412345"


def test_create_keeps_the_facilities_sent_and_drops_repeats():
    body = {**CLINIC_BODY, "facilities": ["PARKING", "PRIVATE_ROOM", "PARKING"]}

    response = make_client(_db(), USER).post(URL, json=body)

    assert response.json()["facilities"] == ["PARKING", "PRIVATE_ROOM"]


def test_create_normalises_the_phone():
    body = {**CLINIC_BODY, "phone": "+977 1 4412345"}

    response = make_client(_db(), USER).post(URL, json=body)

    assert response.json()["phone"] == "01-4412345"


def test_create_accepts_a_mobile_as_the_clinic_phone():
    response = make_client(_db(), USER).post(URL, json={**CLINIC_BODY, "phone": "9841234567"})

    assert response.status_code == 201
    assert response.json()["phone"] == "9841234567"


@pytest.mark.parametrize(
    "change",
    [
        {"name": ""},
        {"name": "   "},
        {"name": "x" * 121},
        {"address": ""},
        {"address": "y" * 201},
        {"phone": "12345"},
        {"phone": ""},
        {"latitude": 0.0, "longitude": 0.0},
        {"latitude": 85.32, "longitude": 27.72},
    ],
    ids=lambda c: "-".join(c),
)
def test_create_rejects_invalid_fields(change):
    db = _db()
    response = make_client(db, USER).post(URL, json={**CLINIC_BODY, **change})

    assert response.status_code == 422
    assert db.clinic.rows == []


@pytest.mark.parametrize("missing", ["name", "address", "phone", "latitude", "longitude"])
def test_create_needs_the_pin_and_the_contact_fields(missing):
    body = {k: v for k, v in CLINIC_BODY.items() if k != missing}

    assert make_client(_db(), USER).post(URL, json=body).status_code == 422


def test_create_rejects_an_unknown_facility():
    response = make_client(_db(), USER).post(
        URL, json={**CLINIC_BODY, "facilities": ["PARKING", "JACUZZI"]}
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "UNKNOWN_FACILITY"


def test_create_cannot_start_open_without_photos():
    response = make_client(_db(), USER).post(URL, json={**CLINIC_BODY, "isActive": True})

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "CLINIC_PHOTOS_MIN"


@pytest.mark.parametrize("user", [PATIENT, ADMIN], ids=["patient", "admin"])
def test_only_therapists_create_clinics_here(user):
    assert make_client(_db(), user).post(URL, json=CLINIC_BODY).status_code == 403


# --- read and owner isolation ------------------------------------------------


def test_list_and_get_return_only_my_clinics():
    db = _db(clinics=[clinic_row("c1"), clinic_row("c2", owner="t-b")])
    client = make_client(db, USER)

    assert [c["id"] for c in client.get(URL).json()["clinics"]] == ["c1"]
    assert client.get(f"{URL}/c1").status_code == 200
    assert client.get(f"{URL}/c2").status_code == 404


def test_another_therapist_cannot_edit_or_delete_my_clinic():
    db = _db(clinics=[clinic_row("c1", name="Mine")])
    client = make_client(db, OTHER_USER)

    assert client.put(f"{URL}/c1", json={**CLINIC_BODY, "name": "Taken"}).status_code == 404
    assert client.delete(f"{URL}/c1").status_code == 404
    assert db.clinic.rows[0].name == "Mine"


# --- edit --------------------------------------------------------------------


def test_edit_changes_the_fields_and_leaves_what_was_not_sent():
    clinic = clinic_row("c1", facilities=["PARKING"], area="Lazimpat", city="Kathmandu")
    db = _db(clinics=[clinic])

    response = make_client(db, USER).put(f"{URL}/c1", json={**CLINIC_BODY, "address": "New road"})

    body = response.json()
    assert body["address"] == "New road"
    assert body["facilities"] == ["PARKING"]
    assert body["area"] == "Lazimpat"
    assert body["isActive"] is True


def test_open_for_bookings_needs_two_photos():
    db = _db(clinics=[clinic_row("c1", isActive=False)], photos=[photo_row("p1", "c1")])

    response = make_client(db, USER).put(f"{URL}/c1", json={**CLINIC_BODY, "isActive": True})

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "CLINIC_PHOTOS_MIN"
    assert db.clinic.rows[0].isActive is False


def test_open_for_bookings_with_two_photos_works():
    db = _db(clinics=[clinic_row("c1", isActive=False)], photos=_two_photos("c1"))

    response = make_client(db, USER).put(f"{URL}/c1", json={**CLINIC_BODY, "isActive": True})

    assert response.status_code == 200
    assert response.json()["isActive"] is True


def test_pausing_the_last_open_clinic_is_refused_while_clinic_visits_are_on():
    db = _db(therapist_row(workMode="BOTH"), clinics=[clinic_row("c1")])

    response = make_client(db, USER).put(f"{URL}/c1", json={**CLINIC_BODY, "isActive": False})

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "CLINIC_REQUIRED"
    assert db.clinic.rows[0].isActive is True


def test_pausing_is_fine_when_another_clinic_stays_open():
    db = _db(
        therapist_row(workMode="CLINIC"), clinics=[clinic_row("c1"), clinic_row("c2")]
    )

    response = make_client(db, USER).put(f"{URL}/c1", json={**CLINIC_BODY, "isActive": False})

    assert response.status_code == 200


def test_pausing_is_fine_in_home_visit_mode():
    db = _db(clinics=[clinic_row("c1")])

    response = make_client(db, USER).put(f"{URL}/c1", json={**CLINIC_BODY, "isActive": False})

    assert response.status_code == 200
    assert response.json()["isActive"] is False


# --- review status -----------------------------------------------------------


@pytest.mark.parametrize("field, value", [
    ("name", "Renamed"),
    ("address", "Elsewhere"),
    ("phone", "01-4999999"),
    ("latitude", 27.73),
    ("longitude", 85.33),
])
def test_changing_what_patients_see_sends_an_approved_clinic_back_to_review(field, value):
    db = _db(clinics=[clinic_row("c1")])

    response = make_client(db, USER).put(f"{URL}/c1", json={**CLINIC_BODY, field: value})

    assert response.json()["reviewStatus"] == "PENDING"


def test_a_rejected_clinic_that_is_fixed_goes_back_to_review_and_loses_its_note():
    db = _db(clinics=[clinic_row("c1", reviewStatus="REJECTED", reviewNote="Blurry photos")])
    client = make_client(db, USER)

    response = client.put(f"{URL}/c1", json={**CLINIC_BODY, "name": "Better name"})

    assert response.json()["reviewStatus"] == "PENDING"
    assert response.json()["reviewNote"] is None


def test_changing_only_facilities_keeps_the_approval():
    db = _db(clinics=[clinic_row("c1", **{k: v for k, v in CLINIC_BODY.items() if k != "address"})])
    body = {**CLINIC_BODY, "address": "Lazimpat", "facilities": ["WASHROOM"]}

    response = make_client(db, USER).put(f"{URL}/c1", json=body)

    assert response.json()["reviewStatus"] == "APPROVED"


# --- the workplace patients see ---------------------------------------------


def test_an_approved_open_clinic_becomes_my_listed_workplace():
    db = _db(clinics=[clinic_row("c1")])

    make_client(db, USER).put(f"{URL}/c1", json={**CLINIC_BODY, "address": "Lazimpat"})

    assert db.therapist.rows[0].clinicId == "c1"


def test_a_clinic_sent_back_to_review_is_unlisted_again():
    db = _db(therapist_row(clinicId="c1"), clinics=[clinic_row("c1")])

    make_client(db, USER).put(f"{URL}/c1", json={**CLINIC_BODY, "name": "Renamed"})

    assert db.therapist.rows[0].clinicId is None


def test_an_admin_assigned_workplace_is_not_replaced():
    shared = clinic_row("shared", owner=None)
    db = _db(therapist_row(clinicId="shared"), clinics=[shared, clinic_row("c1")])

    make_client(db, USER).put(f"{URL}/c1", json={**CLINIC_BODY, "address": "Lazimpat"})

    assert db.therapist.rows[0].clinicId == "shared"


# --- delete ------------------------------------------------------------------


def test_delete_removes_the_clinic_and_its_photos():
    db = _db(clinics=[clinic_row("c1")], photos=_two_photos("c1"))

    response = make_client(db, USER).delete(f"{URL}/c1")

    assert response.status_code == 204
    assert db.clinic.rows == []
    assert db.photos.rows == []


def test_delete_of_the_last_open_clinic_is_refused_while_clinic_visits_are_on():
    db = _db(therapist_row(workMode="CLINIC"), clinics=[clinic_row("c1")])

    response = make_client(db, USER).delete(f"{URL}/c1")

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "CLINIC_REQUIRED"
    assert len(db.clinic.rows) == 1


def test_delete_of_a_paused_clinic_is_fine_in_clinic_mode():
    db = _db(
        therapist_row(workMode="CLINIC"),
        clinics=[clinic_row("c1"), clinic_row("c2", isActive=False)],
    )

    assert make_client(db, USER).delete(f"{URL}/c2").status_code == 204


def test_delete_relists_the_next_clinic_as_my_workplace():
    db = _db(
        therapist_row(clinicId="c1"), clinics=[clinic_row("c1"), clinic_row("c2")]
    )

    make_client(db, USER).delete(f"{URL}/c1")

    assert db.therapist.rows[0].clinicId == "c2"
