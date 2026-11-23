"""SCRUM-149: work mode and the clinics a therapist owns."""

from types import SimpleNamespace

import pytest

from app.models.therapist import TherapistResponse

from .conftest import MOCK_THERAPIST_PROFILE
from .work_fakes import (
    ADMIN,
    OTHER_USER,
    PATIENT,
    USER,
    FakeDb,
    clear_overrides,  # noqa: F401  (fixture)
    clinic_row,
    make_client,
    photo_row,
    photo_token,
    therapist_row,
)

pytestmark = pytest.mark.usefixtures("clear_overrides")


def _db(therapist=None, clinics=(), photos=()):
    others = [therapist_row("t-b", "user-b", latitude=None, longitude=None)]
    return FakeDb([therapist or therapist_row(), *others], clinics, photos)


def _error(response):
    body = response.json()
    return body["detail"]["code"], body["message"]


# --- reading the hub ---------------------------------------------------------


def test_work_defaults_to_home_visits_with_no_clinics():
    client = make_client(_db(), USER)

    body = client.get("/api/v1/therapists/me/work").json()

    assert body == {"workMode": "HOME_VISIT", "serviceAreaSet": True, "clinics": []}


def test_work_reports_service_area_not_set_without_a_base_point():
    db = _db(therapist_row(latitude=None, longitude=None))

    body = make_client(db, USER).get("/api/v1/therapists/me/work").json()

    assert body["serviceAreaSet"] is False


def test_work_lists_only_my_clinics_with_photos():
    db = _db(
        clinics=[clinic_row("c1"), clinic_row("c2", owner="t-b")],
        photos=[photo_row("p1", "c1", 0, "ENTRANCE"), photo_row("p2", "c1", 1)],
    )

    body = make_client(db, USER).get("/api/v1/therapists/me/work").json()

    assert [c["id"] for c in body["clinics"]] == ["c1"]
    clinic = body["clinics"][0]
    assert clinic["photoCount"] == 2
    assert clinic["photos"][0]["caption"] == "ENTRANCE"
    token = photo_token("p1")
    assert clinic["photos"][0]["url"] == f"/api/v1/uploads/clinics/c1/photo-{token}.jpg"
    assert clinic["photos"][0]["thumbUrl"] == f"/api/v1/uploads/clinics/c1/thumb-{token}.jpg"


@pytest.mark.parametrize("user", [PATIENT, ADMIN], ids=["patient", "admin"])
def test_work_is_for_therapists_only(user):
    client = make_client(_db(), user)

    assert client.get("/api/v1/therapists/me/work").status_code == 403
    assert client.put("/api/v1/therapists/me/work-mode", json={"workMode": "BOTH"}).status_code == 403
    assert client.get("/api/v1/therapists/me/clinics").status_code == 403


# --- saving the work mode ----------------------------------------------------


def test_choosing_home_visits_with_a_base_point_saves():
    db = _db(therapist_row(workMode="CLINIC"))
    client = make_client(db, USER)

    response = client.put("/api/v1/therapists/me/work-mode", json={"workMode": "HOME_VISIT"})

    assert response.status_code == 200
    assert response.json()["workMode"] == "HOME_VISIT"
    assert db.therapist.rows[0].workMode == "HOME_VISIT"


@pytest.mark.parametrize("mode", ["HOME_VISIT", "BOTH"])
def test_home_visits_need_a_service_area(mode):
    db = _db(therapist_row(latitude=None, longitude=None))

    response = make_client(db, USER).put(
        "/api/v1/therapists/me/work-mode", json={"workMode": mode}
    )

    assert response.status_code == 422
    assert _error(response)[0] == "SERVICE_AREA_REQUIRED"
    assert db.therapist.rows[0].workMode == "HOME_VISIT"


def test_clinic_only_does_not_need_a_service_area():
    db = _db(
        therapist_row(latitude=None, longitude=None),
        clinics=[clinic_row("c1")],
    )

    response = make_client(db, USER).put(
        "/api/v1/therapists/me/work-mode", json={"workMode": "CLINIC"}
    )

    assert response.status_code == 200


@pytest.mark.parametrize("mode", ["CLINIC", "BOTH"])
def test_clinic_modes_need_an_open_clinic(mode):
    paused = clinic_row("c1", isActive=False)
    rejected = clinic_row("c2", reviewStatus="REJECTED")
    someone_elses = clinic_row("c3", owner="t-b")
    db = _db(clinics=[paused, rejected, someone_elses])

    response = make_client(db, USER).put(
        "/api/v1/therapists/me/work-mode", json={"workMode": mode}
    )

    assert response.status_code == 422
    assert _error(response)[0] == "CLINIC_REQUIRED"


def test_a_clinic_waiting_for_review_counts_as_open():
    db = _db(clinics=[clinic_row("c1", reviewStatus="PENDING")])

    response = make_client(db, USER).put(
        "/api/v1/therapists/me/work-mode", json={"workMode": "BOTH"}
    )

    assert response.status_code == 200


def test_a_workplace_an_admin_assigned_counts_as_a_clinic():
    shared = clinic_row("shared", owner=None)
    db = _db(therapist_row(clinicId="shared", workMode="CLINIC"), clinics=[shared])

    response = make_client(db, USER).put(
        "/api/v1/therapists/me/work-mode", json={"workMode": "CLINIC"}
    )

    assert response.status_code == 200


def test_unknown_work_mode_is_422():
    response = make_client(_db(), USER).put(
        "/api/v1/therapists/me/work-mode", json={"workMode": "ONLINE"}
    )

    assert response.status_code == 422


def test_error_message_is_also_top_level():
    db = _db(therapist_row(latitude=None, longitude=None))

    response = make_client(db, USER).put(
        "/api/v1/therapists/me/work-mode", json={"workMode": "BOTH"}
    )

    assert _error(response)[1] == "Set your service area before offering home visits."
    assert response.json()["detail"]["message"] == response.json()["message"]


def test_i_cannot_change_somebody_elses_mode():
    db = _db()
    client = make_client(db, OTHER_USER)

    client.put("/api/v1/therapists/me/work-mode", json={"workMode": "BOTH"})

    assert db.therapist.rows[0].workMode == "HOME_VISIT"


# --- the public profile ------------------------------------------------------


def _public_profile(**fields):
    return TherapistResponse.model_validate(
        SimpleNamespace(**{**vars(MOCK_THERAPIST_PROFILE), **fields}),
        from_attributes=True,
    )


def test_the_public_profile_says_which_visits_the_therapist_offers():
    assert _public_profile(workMode="BOTH").workMode == "BOTH"


def test_a_profile_without_a_work_mode_reads_as_home_visits():
    assert _public_profile().workMode == "HOME_VISIT"
