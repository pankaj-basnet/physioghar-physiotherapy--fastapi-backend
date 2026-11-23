"""SCRUM-149: a therapist-made clinic stays out of public view until an admin
approves it, and the admin can approve or reject it."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.coverage import clinics_in_area

from .work_fakes import (
    ADMIN,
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


def _db(clinics, photos=(), therapist=None):
    return FakeDb([therapist or therapist_row()], clinics, photos)


def _mixed():
    return [
        clinic_row("live", facilities=["PARKING"]),
        clinic_row("pending", reviewStatus="PENDING"),
        clinic_row("rejected", reviewStatus="REJECTED"),
        clinic_row("paused", isActive=False),
        clinic_row("shared", owner=None),
    ]


# --- public lists ------------------------------------------------------------


@pytest.mark.parametrize("user", [None, PATIENT, USER], ids=["anonymous", "patient", "therapist"])
def test_public_list_shows_only_approved_open_clinics(user):
    client = make_client(_db(_mixed()), user)

    body = client.get("/api/v1/clinics").json()

    assert sorted(c["id"] for c in body["clinics"]) == ["live", "shared"]
    assert body["total"] == 2


def test_public_clinic_carries_facilities_photos_and_pin_but_no_review_state():
    db = _db([clinic_row("live", facilities=["PARKING"])], [photo_row("p1", "live", 0, "ENTRANCE")])

    clinic = make_client(db, None).get("/api/v1/clinics").json()["clinics"][0]

    assert clinic["facilities"] == ["PARKING"]
    assert clinic["isActive"] is True
    assert clinic["latitude"] == 27.72
    assert clinic["photos"] == [
        {
            "id": "p1",
            "url": f"/api/v1/uploads/clinics/live/photo-{photo_token('p1')}.jpg",
            "caption": "ENTRANCE",
            "thumbUrl": f"/api/v1/uploads/clinics/live/thumb-{photo_token('p1')}.jpg",
        }
    ]
    assert "reviewStatus" not in clinic and "reviewNote" not in clinic


def test_an_admin_sees_every_clinic_and_can_filter_by_review_status():
    client = make_client(_db(_mixed()), ADMIN)

    everything = client.get("/api/v1/clinics").json()
    waiting = client.get("/api/v1/clinics?reviewStatus=PENDING").json()

    assert everything["total"] == 5
    assert [c["id"] for c in waiting["clinics"]] == ["pending"]


def test_review_status_filter_is_ignored_for_the_public():
    client = make_client(_db(_mixed()), None)

    body = client.get("/api/v1/clinics?reviewStatus=PENDING").json()

    assert sorted(c["id"] for c in body["clinics"]) == ["live", "shared"]


@pytest.mark.parametrize("clinic_id", ["pending", "rejected", "paused"])
def test_a_hidden_clinic_is_404_to_the_public(clinic_id):
    client = make_client(_db(_mixed()), None)

    assert client.get(f"/api/v1/clinics/{clinic_id}").status_code == 404


def test_a_hidden_clinic_is_visible_to_an_admin():
    client = make_client(_db(_mixed()), ADMIN)

    assert client.get("/api/v1/clinics/pending").status_code == 200


def test_a_live_clinic_by_id_is_public():
    response = make_client(_db(_mixed()), None).get("/api/v1/clinics/live")

    assert response.status_code == 200
    assert response.json()["id"] == "live"


def test_an_unknown_clinic_is_404():
    assert make_client(_db([]), None).get("/api/v1/clinics/nope").status_code == 404


async def test_coverage_map_asks_only_for_approved_open_clinics():
    db = MagicMock()
    db.clinic.find_many = AsyncMock(return_value=[])

    await clinics_in_area(db, None)

    where = db.clinic.find_many.call_args.kwargs["where"]
    assert where == {"reviewStatus": "APPROVED", "isActive": True}


# --- admin review ------------------------------------------------------------


def test_admin_approves_a_clinic_and_the_owner_is_listed_there():
    db = _db([clinic_row("c1", reviewStatus="PENDING")])

    response = make_client(db, ADMIN).post("/api/v1/clinics/c1/approve")

    assert response.status_code == 200
    assert response.json()["reviewStatus"] == "APPROVED"
    assert db.therapist.rows[0].clinicId == "c1"


def test_approving_a_paused_clinic_does_not_list_it_yet():
    db = _db([clinic_row("c1", reviewStatus="PENDING", isActive=False)])

    make_client(db, ADMIN).post("/api/v1/clinics/c1/approve")

    assert db.therapist.rows[0].clinicId is None


def test_admin_rejects_with_a_note_the_owner_can_read():
    db = _db([clinic_row("c1", reviewStatus="PENDING")], therapist=therapist_row(clinicId="c1"))

    response = make_client(db, ADMIN).post(
        "/api/v1/clinics/c1/reject", json={"note": "Photos are blurry"}
    )

    assert response.json()["reviewStatus"] == "REJECTED"
    assert response.json()["reviewNote"] == "Photos are blurry"
    assert db.therapist.rows[0].clinicId is None

    mine = make_client(db, USER).get("/api/v1/therapists/me/clinics/c1").json()
    assert mine["reviewNote"] == "Photos are blurry"


def test_approving_clears_an_earlier_rejection_note():
    db = _db([clinic_row("c1", reviewStatus="REJECTED", reviewNote="Blurry")])

    response = make_client(db, ADMIN).post("/api/v1/clinics/c1/approve")

    assert response.json()["reviewNote"] is None


def test_reject_works_without_a_note():
    db = _db([clinic_row("c1", reviewStatus="PENDING")])

    response = make_client(db, ADMIN).post("/api/v1/clinics/c1/reject", json={})

    assert response.status_code == 200
    assert response.json()["reviewNote"] is None


def test_review_of_an_unknown_clinic_is_404():
    assert make_client(_db([]), ADMIN).post("/api/v1/clinics/nope/approve").status_code == 404


@pytest.mark.parametrize("user", [USER, PATIENT], ids=["therapist", "patient"])
def test_only_admins_review_clinics(user):
    db = _db([clinic_row("c1", reviewStatus="PENDING")])
    client = make_client(db, user)

    assert client.post("/api/v1/clinics/c1/approve").status_code == 403
    assert client.post("/api/v1/clinics/c1/reject", json={}).status_code == 403
    assert db.clinic.rows[0].reviewStatus == "PENDING"
