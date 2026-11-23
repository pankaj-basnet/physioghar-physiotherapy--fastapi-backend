"""SCRUM-149: clinic photo upload, delete and serving."""

import io

import pytest
from PIL import Image

from app.routers import clinic_uploads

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


@pytest.fixture(autouse=True)
def photo_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(clinic_uploads, "CLINICS_ROOT", tmp_path)
    return tmp_path


def _db(clinics, photos=(), therapist=None):
    return FakeDb([therapist or therapist_row(), therapist_row("t-b", "user-b")], clinics, photos)


def _jpeg(color="teal"):
    out = io.BytesIO()
    Image.new("RGB", (640, 480), color).save(out, format="JPEG")
    return out.getvalue()


def _upload(client, clinic_id="c1", caption="ENTRANCE", name="front.jpg", content=None):
    return client.post(
        f"/api/v1/uploads/clinics/{clinic_id}/photos",
        files={"file": (name, content if content is not None else _jpeg(), "image/jpeg")},
        data={"caption": caption} if caption is not None else {},
    )


# --- upload ------------------------------------------------------------------


def test_owner_uploads_a_photo_with_a_label(photo_dir):
    db = _db([clinic_row("c1", reviewStatus="PENDING", isActive=False)])

    response = _upload(make_client(db, USER))

    assert response.status_code == 200
    body = response.json()
    assert body["photoCount"] == 1
    photo = body["photos"][0]
    assert photo["caption"] == "ENTRANCE"
    assert photo["url"].startswith("/api/v1/uploads/clinics/c1/photo-")
    assert "/thumb-" in photo["thumbUrl"]
    files = sorted(p.name for p in (photo_dir / "c1").iterdir())
    assert [f.split("-")[0] for f in files] == ["photo", "thumb"]


def test_photos_are_re_encoded_without_exif(photo_dir):
    image = Image.new("RGB", (100, 80), "red")
    exif = Image.Exif()
    exif[0x010F] = "SomeCamera"
    out = io.BytesIO()
    image.save(out, format="JPEG", exif=exif)
    db = _db([clinic_row("c1")])

    _upload(make_client(db, USER), content=out.getvalue())

    stored = next(p for p in (photo_dir / "c1").iterdir() if p.name.startswith("photo-"))
    assert not Image.open(stored).getexif()


def test_label_defaults_to_other():
    db = _db([clinic_row("c1")])

    response = _upload(make_client(db, USER), caption=None)

    assert response.json()["photos"][0]["caption"] == "OTHER"


def test_unknown_label_is_422_and_nothing_is_stored(photo_dir):
    db = _db([clinic_row("c1")])

    response = _upload(make_client(db, USER), caption="KITCHEN")

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "UNKNOWN_PHOTO_CAPTION"
    assert db.photos.rows == []
    assert not (photo_dir / "c1").exists()


def test_a_ninth_photo_is_refused():
    photos = [photo_row(f"p{i}", "c1", i) for i in range(8)]
    db = _db([clinic_row("c1")], photos)

    response = _upload(make_client(db, USER))

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "CLINIC_PHOTOS_MAX"
    assert len(db.photos.rows) == 8


def test_a_file_that_is_not_an_image_is_refused(photo_dir):
    db = _db([clinic_row("c1")])

    response = _upload(make_client(db, USER), name="notes.jpg", content=b"%PDF-1.4 not a photo")

    assert response.status_code == 400
    assert db.photos.rows == []


def test_a_pdf_is_refused_as_a_clinic_photo():
    db = _db([clinic_row("c1")])

    response = _upload(make_client(db, USER), name="doc.pdf", content=b"%PDF-1.4")

    assert response.status_code == 400


def test_adding_a_photo_to_an_approved_clinic_sends_it_back_to_review():
    db = _db([clinic_row("c1")], therapist=therapist_row(clinicId="c1"))

    response = _upload(make_client(db, USER))

    assert response.json()["reviewStatus"] == "PENDING"
    assert db.therapist.rows[0].clinicId is None


def test_an_admin_upload_does_not_change_the_review_status():
    db = _db([clinic_row("c1")])

    response = _upload(make_client(db, ADMIN))

    assert response.status_code == 200
    assert response.json()["reviewStatus"] == "APPROVED"


def test_another_therapist_cannot_upload_to_my_clinic(photo_dir):
    db = _db([clinic_row("c1")])

    response = _upload(make_client(db, OTHER_USER))

    assert response.status_code == 404
    assert db.photos.rows == []
    assert not (photo_dir / "c1").exists()


def test_a_patient_cannot_upload():
    assert _upload(make_client(_db([clinic_row("c1")]), PATIENT)).status_code == 403


def test_upload_to_a_missing_clinic_is_404():
    assert _upload(make_client(_db([]), USER), clinic_id="nope").status_code == 404


# --- delete ------------------------------------------------------------------


def _delete(client, photo_id, clinic_id="c1"):
    return client.delete(f"/api/v1/uploads/clinics/{clinic_id}/photos/{photo_id}")


def test_delete_removes_the_row_and_the_files(photo_dir):
    db = _db([clinic_row("c1", isActive=False)])
    client = make_client(db, USER)
    uploaded = _upload(client).json()["photos"][0]

    response = _delete(client, uploaded["id"])

    assert response.status_code == 200
    assert response.json()["photoCount"] == 0
    assert list((photo_dir / "c1").iterdir()) == []


def test_deleting_a_photo_below_two_pauses_an_open_clinic():
    photos = [photo_row("p1", "c1", 0), photo_row("p2", "c1", 1)]
    db = _db([clinic_row("c1")], photos, therapist=therapist_row(clinicId="c1"))

    response = _delete(make_client(db, USER), "p1")

    assert response.json()["isActive"] is False
    assert response.json()["photoCount"] == 1
    assert db.therapist.rows[0].clinicId is None


def test_deleting_a_photo_keeps_a_clinic_with_three_open():
    photos = [photo_row(f"p{i}", "c1", i) for i in range(3)]
    db = _db([clinic_row("c1")], photos)

    assert _delete(make_client(db, USER), "p0").json()["isActive"] is True


def test_deleting_an_unknown_photo_is_404():
    db = _db([clinic_row("c1")], [photo_row("p1", "c1")])

    assert _delete(make_client(db, USER), "nope").status_code == 404


def test_another_therapist_cannot_delete_my_photo():
    db = _db([clinic_row("c1")], [photo_row("p1", "c1")])

    assert _delete(make_client(db, OTHER_USER), "p1").status_code == 404
    assert len(db.photos.rows) == 1


def test_a_photo_of_another_clinic_cannot_be_deleted_through_mine():
    db = _db(
        [clinic_row("c1"), clinic_row("c2", owner="t-b")],
        [photo_row("p9", "c2")],
    )

    assert _delete(make_client(db, USER), "p9").status_code == 404
    assert len(db.photos.rows) == 1


# --- serving -----------------------------------------------------------------


def _serve(client, clinic_id="c1", name="x"):
    return client.get(f"/api/v1/uploads/clinics/{clinic_id}/{name}")


def _stored_photo(photo_dir, clinic_id="c1"):
    folder = photo_dir / clinic_id
    folder.mkdir(parents=True, exist_ok=True)
    name = f"photo-{photo_token('x')}.jpg"
    (folder / name).write_bytes(_jpeg())
    return name


def test_an_approved_open_clinic_photo_is_public(photo_dir):
    name = _stored_photo(photo_dir)
    client = make_client(_db([clinic_row("c1")]), None)

    response = _serve(client, name=name)

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"


@pytest.mark.parametrize(
    "state",
    [{"reviewStatus": "PENDING"}, {"reviewStatus": "REJECTED"}, {"isActive": False}],
    ids=["pending", "rejected", "paused"],
)
def test_a_hidden_clinic_photo_is_not_public(photo_dir, state):
    name = _stored_photo(photo_dir)
    client = make_client(_db([clinic_row("c1", **state)]), None)

    assert _serve(client, name=name).status_code == 404


def test_a_hidden_clinic_photo_is_hidden_from_other_therapists_and_patients(photo_dir):
    name = _stored_photo(photo_dir)
    db = _db([clinic_row("c1", reviewStatus="PENDING")])

    assert _serve(make_client(db, OTHER_USER), name=name).status_code == 404
    assert _serve(make_client(db, PATIENT), name=name).status_code == 404


@pytest.mark.parametrize("user", [USER, ADMIN], ids=["owner", "admin"])
def test_the_owner_and_admins_see_a_hidden_clinic_photo(photo_dir, user):
    name = _stored_photo(photo_dir)
    db = _db([clinic_row("c1", reviewStatus="PENDING")])

    assert _serve(make_client(db, user), name=name).status_code == 200


def test_a_missing_file_is_404(photo_dir):
    client = make_client(_db([clinic_row("c1")]), None)

    assert _serve(client, name="photo-abcdef.jpg").status_code == 404


def test_a_missing_clinic_is_404():
    assert _serve(make_client(_db([]), None), clinic_id="nope").status_code == 404


def test_path_traversal_is_refused(photo_dir):
    (photo_dir.parent / "secret.txt").write_text("secret")
    client = make_client(_db([clinic_row("c1")]), None)

    response = _serve(client, name="..%2F..%2Fsecret.txt")

    assert response.status_code in (403, 404)
    assert "secret" not in response.text
