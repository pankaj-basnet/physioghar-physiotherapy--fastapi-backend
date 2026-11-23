"""Profile photos: resized on upload, thumbnailed, cached, and shown to others.

The mobile app draws a person's photo at 40-64dp on every card, and until now
the server kept whatever bytes were uploaded -- up to 10 MB -- and handed out
the same file for the avatar and the full-screen view. A list of twenty
therapists could cost a phone two hundred megabytes of circles. These pin the
fix: every photo is re-encoded into a bounded main image and a 256px thumbnail,
the public responses carry both links, and the files are served so a client can
cache them for good.
"""

import io
from datetime import datetime
from types import SimpleNamespace

import pytest
from PIL import Image

from app import media
from app.media import (
    InvalidImage,
    first_photo_url,
    is_immutable_photo_file,
    process_profile_photo,
    thumb_url,
)

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_USER

NOW = datetime(2024, 6, 15, 10, 30, 0)


def _encode(image: Image.Image, fmt: str = "PNG", **kwargs) -> bytes:
    out = io.BytesIO()
    image.save(out, fmt, **kwargs)
    return out.getvalue()


def _open(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


class TestProcessing:
    def test_a_big_photo_is_bounded(self):
        main, thumb = process_profile_photo(_encode(Image.new("RGB", (3000, 2000))))

        assert _open(main).size == (1024, 683), "scaled to fit, aspect kept"
        assert _open(thumb).size == (256, 256)

    def test_a_small_photo_is_not_blown_up(self):
        main, _ = process_profile_photo(_encode(Image.new("RGB", (300, 200))))

        assert _open(main).size == (300, 200)

    def test_everything_comes_out_a_jpeg(self):
        for fmt in ("PNG", "GIF", "WEBP", "JPEG"):
            main, thumb = process_profile_photo(_encode(Image.new("RGB", (40, 40)), fmt))
            assert _open(main).format == "JPEG", fmt
            assert _open(thumb).format == "JPEG", fmt

    def test_the_thumbnail_is_a_square_crop_not_a_letterbox(self):
        # A wide stripe on the left, solid red on the right. A centre crop of a
        # 400x200 image keeps the middle 200x200, so the left stripe is gone.
        image = Image.new("RGB", (400, 200), (255, 0, 0))
        image.paste((0, 0, 255), (0, 0, 100, 200))
        _, thumb = process_profile_photo(_encode(image))

        pixel = _open(thumb).getpixel((5, 128))
        assert pixel[0] > 200 and pixel[2] < 60, "left edge is red, not the blue stripe"

    def test_transparency_goes_onto_white_not_black(self):
        _, thumb = process_profile_photo(
            _encode(Image.new("RGBA", (50, 50), (0, 0, 0, 0)))
        )

        assert all(c > 240 for c in _open(thumb).getpixel((10, 10)))

    def test_exif_rotation_is_applied(self):
        # A portrait phone photo is stored sideways with an orientation flag.
        # Dropping the flag without applying it puts every portrait on its side.
        image = Image.new("RGB", (200, 100), (0, 128, 0))
        exif = Image.Exif()
        exif[0x0112] = 6  # rotate 90 degrees clockwise to display
        main, _ = process_profile_photo(_encode(image, "JPEG", exif=exif))

        assert _open(main).size == (100, 200)

    def test_exif_is_stripped(self):
        # Phone photos carry the position they were taken at.
        image = Image.new("RGB", (64, 64))
        exif = Image.Exif()
        exif[0x010F] = "SomePhoneMaker"
        exif[0x0112] = 1
        main, thumb = process_profile_photo(_encode(image, "JPEG", exif=exif))

        assert not _open(main).getexif()
        assert not _open(thumb).getexif()

    def test_garbage_is_refused(self):
        with pytest.raises(InvalidImage):
            process_profile_photo(b"this is not an image at all")

    def test_a_file_with_the_right_first_bytes_is_still_refused(self):
        # The upload endpoint's magic-byte sniff passes this; decoding does not.
        with pytest.raises(InvalidImage):
            process_profile_photo(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

    def test_a_truncated_image_is_refused(self):
        whole = _encode(Image.new("RGB", (400, 400), (1, 2, 3)), "JPEG")
        with pytest.raises(InvalidImage):
            process_profile_photo(whole[: len(whole) // 3])

    def test_a_decompression_bomb_is_refused(self):
        # Tiny to store, enormous to decode: 1-bit, 110 megapixels.
        bomb = _encode(Image.new("1", (11000, 10000)))
        assert len(bomb) < 1_000_000
        with pytest.raises(InvalidImage):
            process_profile_photo(bomb)

    def test_the_output_is_small(self):
        noisy = Image.effect_noise((2400, 2400), 60).convert("RGB")
        main, thumb = process_profile_photo(_encode(noisy))

        assert len(main) < 1_200_000
        assert len(thumb) < 60_000, "a thumbnail is what keeps a list cheap"


class TestUrls:
    def test_a_thumbnail_sits_beside_its_photo(self):
        url = "/api/v1/uploads/therapists/t1/photo-abc123.jpg?name=me.jpg&size=900"
        assert thumb_url(url) == "/api/v1/uploads/therapists/t1/thumb-abc123.jpg"

    def test_an_older_png_photo_still_gets_a_jpeg_thumbnail(self):
        # Uploaded before thumbnails existed. The thumbnail is built the first
        # time it is asked for, so its name has to be derivable now.
        assert thumb_url("/x/photo-ff00.png") == "/x/thumb-ff00.jpg"

    def test_nothing_in_nothing_out(self):
        assert thumb_url(None) is None
        assert thumb_url("") is None

    def test_a_document_has_no_thumbnail(self):
        assert thumb_url("/api/v1/uploads/therapists/t1/licence.pdf") is None

    def test_the_photo_is_found_among_other_media(self):
        urls = "/u/t1/licence.pdf,/u/t1/photo-aa11.jpg?name=a,/u/t1/other.png"
        assert first_photo_url(urls) == "/u/t1/photo-aa11.jpg?name=a"

    def test_a_document_at_the_front_is_not_an_avatar(self):
        assert first_photo_url("/u/t1/licence.pdf,/u/t1/cert.png") is None

    def test_empty_media_has_no_photo(self):
        assert first_photo_url(None) is None
        assert first_photo_url("") is None
        assert first_photo_url(" , ") is None

    def test_only_photos_and_thumbnails_are_immutable(self):
        assert is_immutable_photo_file("photo-ab12.jpg")
        assert is_immutable_photo_file("thumb-ab12.jpg")
        assert not is_immutable_photo_file("licence.pdf")
        assert not is_immutable_photo_file("photo-notHex.jpg")
        assert not is_immutable_photo_file("thumb-ab12.png")


def _therapist_row(media_urls: str = ""):
    return SimpleNamespace(
        id="therapist-1",
        userId="therapist-user-1",
        name="Dr. Therapist",
        specialty="Physiotherapy",
        city="Kathmandu",
        gender="Male",
        price=1500.0,
        experience=5,
        bio="",
        rating=4.5,
        reviews=3,
        mediaUrls=media_urls,
        createdAt=NOW,
        updatedAt=NOW,
    )


def _profile_row(photo=None, user_id="patient-1"):
    return SimpleNamespace(id="profile-1", userId=user_id, photo=photo)


@pytest.fixture
def therapist_dir(tmp_path, monkeypatch):
    from app.routers import uploads

    monkeypatch.setattr(uploads, "THERAPISTS_ROOT", tmp_path)
    return tmp_path


@pytest.fixture
def patient_dir(tmp_path, monkeypatch):
    from app.routers import uploads

    monkeypatch.setattr(uploads, "PATIENTS_ROOT", tmp_path)
    return tmp_path


def _photo_upload(width=2000, height=1500, fmt="JPEG", name="me.jpg"):
    return {"file": (name, _encode(Image.new("RGB", (width, height), (40, 90, 160)), fmt), "image/jpeg")}


class TestTherapistUpload:
    URL = "/api/v1/uploads/therapists/therapist-1/photo"

    def test_a_photo_and_its_thumbnail_are_stored(
        self, therapist_client, mock_db, therapist_dir
    ):
        mock_db.therapist.find_unique.return_value = _therapist_row("")

        res = therapist_client.post(self.URL, files=_photo_upload())

        assert res.status_code == 200
        body = res.json()
        assert "/photo-" in body["url"] and "/thumb-" in body["thumbUrl"]

        files = sorted(p.name for p in (therapist_dir / "therapist-1").iterdir())
        assert len(files) == 2
        photo = next(f for f in files if f.startswith("photo-"))
        thumb = next(f for f in files if f.startswith("thumb-"))
        assert photo.endswith(".jpg") and thumb.endswith(".jpg")
        assert photo[len("photo-") :] == thumb[len("thumb-") :], "one id for the pair"
        assert _open((therapist_dir / "therapist-1" / photo).read_bytes()).size == (1024, 768)
        assert _open((therapist_dir / "therapist-1" / thumb).read_bytes()).size == (256, 256)

    def test_the_thumbnail_link_matches_the_stored_file(
        self, therapist_client, mock_db, therapist_dir
    ):
        mock_db.therapist.find_unique.return_value = _therapist_row("")

        body = therapist_client.post(self.URL, files=_photo_upload()).json()

        stored = body["thumbUrl"].rsplit("/", 1)[-1]
        assert (therapist_dir / "therapist-1" / stored).is_file()

    def test_the_stored_size_is_the_size_after_resizing(
        self, therapist_client, mock_db, therapist_dir
    ):
        mock_db.therapist.find_unique.return_value = _therapist_row("")

        body = therapist_client.post(self.URL, files=_photo_upload()).json()

        stored = next((therapist_dir / "therapist-1").glob("photo-*.jpg"))
        assert f"size={stored.stat().st_size}" in body["url"]

    def test_a_new_photo_replaces_the_old_one(
        self, therapist_client, mock_db, therapist_dir
    ):
        old = "/api/v1/uploads/therapists/therapist-1/photo-aaaa1111.jpg?name=old.jpg"
        doc = "/api/v1/uploads/therapists/therapist-1/licence.pdf"
        mock_db.therapist.find_unique.return_value = _therapist_row(f"{old},{doc}")
        folder = therapist_dir / "therapist-1"
        folder.mkdir()
        (folder / "photo-aaaa1111.jpg").write_bytes(b"old")
        (folder / "thumb-aaaa1111.jpg").write_bytes(b"old")
        (folder / "licence.pdf").write_bytes(b"%PDF-")

        body = therapist_client.post(self.URL, files=_photo_upload()).json()

        assert not (folder / "photo-aaaa1111.jpg").exists()
        assert not (folder / "thumb-aaaa1111.jpg").exists()
        assert (folder / "licence.pdf").exists(), "a document is not a photo"
        saved = mock_db.therapist.update.await_args.kwargs["data"]["mediaUrls"].split(",")
        assert saved == [body["url"], doc]

    def test_a_png_with_transparency_is_accepted_and_becomes_a_jpeg(
        self, therapist_client, mock_db, therapist_dir
    ):
        mock_db.therapist.find_unique.return_value = _therapist_row("")
        files = {
            "file": ("logo.png", _encode(Image.new("RGBA", (300, 300), (0, 0, 0, 0))), "image/png")
        }

        res = therapist_client.post(self.URL, files=files)

        assert res.status_code == 200
        assert res.json()["url"].split("?")[0].endswith(".jpg")

    def test_a_file_that_only_looks_like_an_image_is_refused_and_not_stored(
        self, therapist_client, mock_db, therapist_dir
    ):
        mock_db.therapist.find_unique.return_value = _therapist_row("")
        fake = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

        res = therapist_client.post(self.URL, files={"file": ("a.png", fake, "image/png")})

        assert res.status_code == 400
        assert not any(therapist_dir.rglob("*.jpg"))
        mock_db.therapist.update.assert_not_awaited()

    def test_delete_removes_the_thumbnail_too(
        self, therapist_client, mock_db, therapist_dir
    ):
        url = "/api/v1/uploads/therapists/therapist-1/photo-bbbb2222.jpg"
        mock_db.therapist.find_unique.return_value = _therapist_row(url)
        folder = therapist_dir / "therapist-1"
        folder.mkdir()
        (folder / "photo-bbbb2222.jpg").write_bytes(b"x")
        (folder / "thumb-bbbb2222.jpg").write_bytes(b"x")

        res = therapist_client.delete(self.URL)

        assert res.status_code == 200
        assert not list(folder.iterdir())


class TestPatientUpload:
    URL = "/api/v1/uploads/patients/profile-1/photo"

    def test_a_photo_and_thumbnail_are_stored_and_linked(
        self, patient_client, mock_db, patient_dir
    ):
        mock_db.patientprofile.find_unique.return_value = _profile_row()

        res = patient_client.post(self.URL, files=_photo_upload(name="me.png", fmt="PNG"))

        assert res.status_code == 200
        body = res.json()
        assert "/photo-" in body["url"] and "/thumb-" in body["thumbUrl"]
        saved = mock_db.patientprofile.update.await_args.kwargs["data"]["photo"]
        assert saved == body["url"]
        assert len(list((patient_dir / "profile-1").iterdir())) == 2

    def test_replacing_deletes_the_old_pair(self, patient_client, mock_db, patient_dir):
        old = "/api/v1/uploads/patients/profile-1/photo-cccc3333.jpg?name=o.jpg"
        mock_db.patientprofile.find_unique.return_value = _profile_row(old)
        folder = patient_dir / "profile-1"
        folder.mkdir()
        (folder / "photo-cccc3333.jpg").write_bytes(b"old")
        (folder / "thumb-cccc3333.jpg").write_bytes(b"old")

        patient_client.post(self.URL, files=_photo_upload())

        names = {p.name for p in folder.iterdir()}
        assert "photo-cccc3333.jpg" not in names and "thumb-cccc3333.jpg" not in names
        assert len(names) == 2

    def test_delete_clears_the_pair_and_the_link(self, patient_client, mock_db, patient_dir):
        old = "/api/v1/uploads/patients/profile-1/photo-dddd4444.jpg"
        mock_db.patientprofile.find_unique.return_value = _profile_row(old)
        folder = patient_dir / "profile-1"
        folder.mkdir()
        (folder / "photo-dddd4444.jpg").write_bytes(b"x")
        (folder / "thumb-dddd4444.jpg").write_bytes(b"x")

        res = patient_client.delete(self.URL)

        assert res.status_code == 200
        assert not list(folder.iterdir())
        assert mock_db.patientprofile.update.await_args.kwargs["data"] == {"photo": None}


def _jpeg_bytes(size=(600, 400)) -> bytes:
    return _encode(Image.new("RGB", size, (200, 30, 30)), "JPEG")


class TestServing:
    def test_a_photo_is_served_for_a_year(self, patient_client, therapist_dir):
        folder = therapist_dir / "therapist-1"
        folder.mkdir()
        (folder / "photo-ab12.jpg").write_bytes(_jpeg_bytes())

        res = patient_client.get("/api/v1/uploads/therapists/therapist-1/photo-ab12.jpg")

        assert res.status_code == 200
        cache = res.headers["cache-control"]
        assert "max-age=31536000" in cache and "immutable" in cache
        assert "private" in cache, "behind a login, so no shared cache"

    def test_a_document_is_not_cached_that_way(self, therapist_client, mock_db, therapist_dir):
        folder = therapist_dir / "therapist-1"
        folder.mkdir()
        (folder / "licence.pdf").write_bytes(b"%PDF-1.4")
        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            id="therapist-1", userId="therapist-user-1"
        )

        res = therapist_client.get("/api/v1/uploads/therapists/therapist-1/licence.pdf")

        assert res.status_code == 200
        assert "immutable" not in res.headers.get("cache-control", "")

    def test_a_missing_thumbnail_is_built_from_an_older_photo(
        self, patient_client, therapist_dir
    ):
        # Uploaded before thumbnails existed: only photo-<id>.png is on disk.
        folder = therapist_dir / "therapist-1"
        folder.mkdir()
        (folder / "photo-0a0a.png").write_bytes(_encode(Image.new("RGB", (900, 700))))

        res = patient_client.get("/api/v1/uploads/therapists/therapist-1/thumb-0a0a.jpg")

        assert res.status_code == 200
        assert _open(res.content).size == (256, 256)
        assert (folder / "thumb-0a0a.jpg").is_file(), "kept, so it is made only once"

    def test_a_thumbnail_with_no_photo_behind_it_is_a_404(
        self, patient_client, therapist_dir
    ):
        (therapist_dir / "therapist-1").mkdir()

        res = patient_client.get("/api/v1/uploads/therapists/therapist-1/thumb-dead.jpg")

        assert res.status_code == 404

    def test_a_photo_that_is_not_there_is_a_404(self, patient_client, therapist_dir):
        (therapist_dir / "therapist-1").mkdir()

        res = patient_client.get("/api/v1/uploads/therapists/therapist-1/photo-beef.jpg")

        assert res.status_code == 404

    def test_a_path_that_climbs_out_of_the_folder_is_refused(
        self, patient_client, therapist_dir
    ):
        (therapist_dir / "therapist-1").mkdir()

        res = patient_client.get(
            "/api/v1/uploads/therapists/therapist-1/..%2F..%2Fsecret.txt"
        )

        assert res.status_code in (403, 404)


class TestWhoMaySeeAPatientsPhoto:
    """A therapist's photo is a public profile. A patient's is personal: the
    patient, an admin, and a therapist the patient has booked."""

    URL = "/api/v1/uploads/patients/profile-1/photo-ab12.jpg"

    @pytest.fixture(autouse=True)
    def _file(self, patient_dir):
        folder = patient_dir / "profile-1"
        folder.mkdir()
        (folder / "photo-ab12.jpg").write_bytes(_jpeg_bytes())

    def test_the_patient_themselves(self, patient_client, mock_db):
        mock_db.patientprofile.find_unique.return_value = _profile_row(user_id="patient-1")

        assert patient_client.get(self.URL).status_code == 200

    def test_another_patient_is_refused(self, patient_client, mock_db):
        mock_db.patientprofile.find_unique.return_value = _profile_row(user_id="someone-else")

        assert patient_client.get(self.URL).status_code == 403

    def test_a_therapist_with_a_booking_with_them(self, therapist_client, mock_db):
        mock_db.patientprofile.find_unique.return_value = _profile_row(user_id="patient-1")
        mock_db.therapist.find_unique.return_value = _therapist_row()
        mock_db.session.count.return_value = 2

        assert therapist_client.get(self.URL).status_code == 200
        where = mock_db.session.count.await_args.kwargs["where"]
        assert where["therapistId"] == "therapist-1"
        assert where["patientId"] == "patient-1"
        assert set(where["status"]["notIn"]) == {"CANCELLED", "PENDING_HOLD"}, (
            "a cancelled or unpaid session is not a booking"
        )

    def test_a_therapist_who_has_never_seen_them_is_refused(
        self, therapist_client, mock_db
    ):
        mock_db.patientprofile.find_unique.return_value = _profile_row(user_id="patient-1")
        mock_db.therapist.find_unique.return_value = _therapist_row()
        mock_db.session.count.return_value = 0

        assert therapist_client.get(self.URL).status_code == 403

    def test_an_admin(self, admin_client, mock_db):
        assert admin_client.get(self.URL).status_code == 200

    def test_a_photo_for_a_profile_that_does_not_exist_is_refused(
        self, therapist_client, mock_db
    ):
        mock_db.patientprofile.find_unique.return_value = None

        assert therapist_client.get(self.URL).status_code == 403

    def test_the_thumbnail_is_guarded_the_same_way(self, patient_client, mock_db, patient_dir):
        (patient_dir / "profile-1" / "thumb-ab12.jpg").write_bytes(_jpeg_bytes((256, 256)))
        mock_db.patientprofile.find_unique.return_value = _profile_row(user_id="someone-else")

        res = patient_client.get("/api/v1/uploads/patients/profile-1/thumb-ab12.jpg")

        assert res.status_code == 403


PHOTO = "/api/v1/uploads/therapists/therapist-1/photo-ab12.jpg?name=me.jpg&size=9000"
LICENCE = "/api/v1/uploads/therapists/therapist-1/licence.pdf"


class TestTherapistsCarryTheirPhoto:
    """The public list and detail gave no photo at all: only the therapist's own
    profile did, so nobody else could ever see it."""

    def test_the_list_has_a_photo_and_a_thumbnail(self, client, mock_db):
        mock_db.therapist.find_many.return_value = [_therapist_row(f"{LICENCE},{PHOTO}")]
        mock_db.therapist.count.return_value = 1

        item = client.get("/api/v1/therapists").json()["therapists"][0]

        assert item["photo"] == PHOTO
        assert item["photoThumb"] == "/api/v1/uploads/therapists/therapist-1/thumb-ab12.jpg"

    def test_media_urls_themselves_are_not_published(self, client, mock_db):
        # The list holds documents too; it is the therapist's, not the public's.
        mock_db.therapist.find_many.return_value = [_therapist_row(f"{LICENCE},{PHOTO}")]
        mock_db.therapist.count.return_value = 1

        item = client.get("/api/v1/therapists").json()["therapists"][0]

        assert "mediaUrls" not in item
        assert "licence" not in str(item)

    def test_a_therapist_with_no_photo_has_null_links(self, client, mock_db):
        mock_db.therapist.find_many.return_value = [_therapist_row(LICENCE)]
        mock_db.therapist.count.return_value = 1

        item = client.get("/api/v1/therapists").json()["therapists"][0]

        assert item["photo"] is None and item["photoThumb"] is None

    def test_the_detail_has_them_too(self, client, mock_db):
        mock_db.therapist.find_unique.return_value = _therapist_row(PHOTO)
        mock_db.user.find_unique.return_value = SimpleNamespace(
            id="therapist-user-1", status="APPROVED"
        )

        body = client.get("/api/v1/therapists/therapist-1").json()

        assert body["photo"] == PHOTO
        assert body["photoThumb"].endswith("/thumb-ab12.jpg")

    def test_a_row_with_no_media_field_at_all_still_serialises(self, client, mock_db):
        from .conftest import MOCK_THERAPIST_PROFILE

        mock_db.therapist.find_many.return_value = [MOCK_THERAPIST_PROFILE]
        mock_db.therapist.count.return_value = 1

        res = client.get("/api/v1/therapists")

        assert res.status_code == 200
        assert res.json()["therapists"][0]["photo"] is None


class TestPatientPhotoOnTherapistViews:
    def _session(self, photo):
        from .conftest import MOCK_SESSION

        profile = SimpleNamespace(photo=photo) if photo is not None else None
        patient = SimpleNamespace(
            id="patient-1", name="Asha Rai", phone="9800000001", patientProfile=profile
        )
        data = dict(vars(MOCK_SESSION))
        data.update(patient=patient, therapist=None, familyMember=None)
        return SimpleNamespace(**data)

    def test_the_therapists_session_list_shows_the_patients_photo(
        self, therapist_client, mock_db
    ):
        from .conftest import MOCK_THERAPIST_PROFILE

        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_many.return_value = [
            self._session("/api/v1/uploads/patients/profile-1/photo-ee55.jpg?name=a")
        ]
        mock_db.session.count.return_value = 1

        item = therapist_client.get("/api/v1/sessions").json()["sessions"][0]

        assert item["patientPhoto"].startswith("/api/v1/uploads/patients/profile-1/photo-ee55")
        assert item["patientPhotoThumb"] == "/api/v1/uploads/patients/profile-1/thumb-ee55.jpg"

    def test_the_query_loads_the_profile_so_it_is_one_trip_not_one_per_row(
        self, therapist_client, mock_db
    ):
        from .conftest import MOCK_THERAPIST_PROFILE

        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_many.return_value = []
        mock_db.session.count.return_value = 0

        therapist_client.get("/api/v1/sessions")

        include = mock_db.session.find_many.await_args.kwargs["include"]
        assert include["patient"] == {"include": {"patientProfile": True}}

    def test_a_patient_without_a_photo_is_null(self, therapist_client, mock_db):
        from .conftest import MOCK_THERAPIST_PROFILE

        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_many.return_value = [self._session(None)]
        mock_db.session.count.return_value = 1

        item = therapist_client.get("/api/v1/sessions").json()["sessions"][0]

        assert item["patientPhoto"] is None and item["patientPhotoThumb"] is None

    def test_a_patients_own_list_never_carries_a_photo(self, patient_client, mock_db):
        from .conftest import MOCK_SESSION

        mock_db.session.find_many.return_value = [MOCK_SESSION]
        mock_db.session.count.return_value = 1

        item = patient_client.get("/api/v1/sessions").json()["sessions"][0]

        assert item["patientPhoto"] is None

    def test_my_patients_carries_it(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = _therapist_row()
        mock_db.session.find_many.return_value = [
            SimpleNamespace(patientId="patient-1", date=NOW, notes="")
        ]
        mock_db.user.count.return_value = 1
        mock_db.user.find_many.return_value = [
            SimpleNamespace(
                id="patient-1",
                name="Asha Rai",
                phone="9800000001",
                condition="Back pain",
                patientProfile=SimpleNamespace(
                    photo="/api/v1/uploads/patients/profile-1/photo-ff66.jpg"
                ),
            )
        ]

        patient = therapist_client.get("/api/v1/patients/my-patients").json()["patients"][0]

        assert patient["photo"].endswith("photo-ff66.jpg")
        assert patient["photoThumb"].endswith("thumb-ff66.jpg")
        assert mock_db.user.find_many.await_args.kwargs["include"] == {"patientProfile": True}


class TestOwnProfiles:
    def test_the_patients_own_profile_has_a_thumbnail_link(self, patient_client, mock_db):
        profile = SimpleNamespace(
            id="profile-1", userId="patient-1", name="Asha", phone="9800000001",
            city="Lalitpur", photo="/api/v1/uploads/patients/profile-1/photo-aa77.jpg",
            address=None, history=None, dob=None, age=None, gender="Any", condition=None,
            emergencyName=None, emergencyRelation=None, emergencyPhone=None,
            notifEmail=True, notifSms=False, createdAt=NOW, updatedAt=NOW,
        )
        mock_db.patientprofile.find_unique.return_value = profile
        mock_db.user.find_unique.return_value = SimpleNamespace(condition=None, phone="9800000001")

        body = patient_client.get("/api/v1/patients/me/profile").json()

        assert body["photo"].endswith("photo-aa77.jpg")
        assert body["photoThumb"].endswith("thumb-aa77.jpg")


class TestTherapistPhotoOnSessions:
    def test_a_patients_session_list_shows_the_therapists_photo(
        self, patient_client, mock_db
    ):
        from .conftest import MOCK_SESSION

        therapist = _therapist_row(f"{LICENCE},{PHOTO}")
        data = dict(vars(MOCK_SESSION))
        data.update(therapist=therapist, familyMember=None)
        mock_db.session.find_many.return_value = [SimpleNamespace(**data)]
        mock_db.session.count.return_value = 1

        item = patient_client.get("/api/v1/sessions").json()["sessions"][0]

        assert item["therapistPhoto"] == PHOTO
        assert item["therapistPhotoThumb"].endswith("/thumb-ab12.jpg")

    def test_no_photo_is_null(self, patient_client, mock_db):
        from .conftest import MOCK_SESSION

        data = dict(vars(MOCK_SESSION))
        data.update(therapist=_therapist_row(LICENCE), familyMember=None)
        mock_db.session.find_many.return_value = [SimpleNamespace(**data)]
        mock_db.session.count.return_value = 1

        item = patient_client.get("/api/v1/sessions").json()["sessions"][0]

        assert item["therapistPhoto"] is None and item["therapistPhotoThumb"] is None


class TestDashboardNextSession:
    def test_the_next_session_card_carries_the_therapists_photo(
        self, patient_client, mock_db
    ):
        from datetime import timedelta, timezone

        soon = datetime.now(timezone.utc) + timedelta(days=2)
        mock_db.user.find_unique.return_value = SimpleNamespace(
            name="Asha", referralCode="SAHA-1", id="patient-1"
        )
        mock_db.session.count.return_value = 1
        mock_db.session.find_many.return_value = [
            SimpleNamespace(
                id="s1", therapistId="therapist-1", date=soon, time="10:00",
                type="HOME_VISIT", status="SCHEDULED",
            )
        ]
        mock_db.therapist.find_unique.return_value = _therapist_row(f"{LICENCE},{PHOTO}")

        body = patient_client.get("/api/v1/patients/me/dashboard").json()

        assert body["nextSession"]["therapistPhoto"] == PHOTO
        assert body["nextSession"]["therapistPhotoThumb"].endswith("/thumb-ab12.jpg")


class TestThePolicy:
    """One rule decides who is shown a patient's photo, wherever it appears."""

    def test_a_real_booking_shows_it(self):
        from app.services.photo_policy import patient_photo_links

        for status in ("SCHEDULED", "IN_PROGRESS", "COMPLETED",
                       "RESCHEDULE_REQUESTED", "DECLINE_REQUESTED"):
            photo, thumb = patient_photo_links("/u/p/photo-ab12.jpg", status)
            assert photo and thumb.endswith("thumb-ab12.jpg"), status

    def test_a_cancelled_or_unpaid_one_does_not(self):
        from app.services.photo_policy import patient_photo_links

        for status in ("CANCELLED", "PENDING_HOLD"):
            assert patient_photo_links("/u/p/photo-ab12.jpg", status) == (None, None)

    def test_no_photo_is_no_photo(self):
        from app.services.photo_policy import patient_photo_links

        assert patient_photo_links(None, "SCHEDULED") == (None, None)
        assert patient_photo_links("", "SCHEDULED") == (None, None)

    def test_an_enum_status_works_like_a_string(self):
        from enum import Enum

        from app.services.photo_policy import is_real_booking

        class Status(str, Enum):
            CANCELLED = "CANCELLED"
            SCHEDULED = "SCHEDULED"

        assert not is_real_booking(Status.CANCELLED)
        assert is_real_booking(Status.SCHEDULED)


def _patient_session(status, photo="/api/v1/uploads/patients/profile-1/photo-ee55.jpg"):
    from .conftest import MOCK_SESSION

    data = dict(vars(MOCK_SESSION))
    data.update(
        status=status,
        patient=SimpleNamespace(
            id="patient-1", name="Asha Rai", phone="9800000001",
            patientProfile=SimpleNamespace(photo=photo),
        ),
        therapist=None,
        familyMember=None,
    )
    return SimpleNamespace(**data)


class TestACancelledBookingShowsNoPhoto:
    def test_in_the_sessions_list(self, therapist_client, mock_db):
        from .conftest import MOCK_THERAPIST_PROFILE

        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_many.return_value = [
            _patient_session("SCHEDULED"),
            _patient_session("CANCELLED"),
        ]
        mock_db.session.count.return_value = 2

        rows = therapist_client.get("/api/v1/sessions").json()["sessions"]

        shown = {r["status"]: r["patientPhotoThumb"] for r in rows}
        assert shown["SCHEDULED"] is not None
        assert shown["CANCELLED"] is None

    def _my_patients(self, therapist_client, mock_db, statuses):
        mock_db.therapist.find_unique.return_value = _therapist_row()
        mock_db.session.find_many.return_value = [
            SimpleNamespace(patientId="patient-1", date=NOW, notes="", status=s)
            for s in statuses
        ]
        mock_db.user.count.return_value = 1
        mock_db.user.find_many.return_value = [
            SimpleNamespace(
                id="patient-1", name="Asha", phone="9800000001", condition="",
                patientProfile=SimpleNamespace(
                    photo="/api/v1/uploads/patients/profile-1/photo-ff66.jpg"
                ),
            )
        ]
        return therapist_client.get("/api/v1/patients/my-patients").json()["patients"][0]

    def test_in_the_patients_list_when_that_is_all_there_is(self, therapist_client, mock_db):
        patient = self._my_patients(therapist_client, mock_db, ["CANCELLED", "PENDING_HOLD"])

        assert patient["photo"] is None and patient["photoThumb"] is None

    def test_but_one_real_booking_among_them_is_enough(self, therapist_client, mock_db):
        patient = self._my_patients(therapist_client, mock_db, ["CANCELLED", "COMPLETED"])

        assert patient["photoThumb"].endswith("thumb-ff66.jpg")


class TestTherapistDashboard:
    @pytest.fixture
    def dashboard(self, therapist_client, mock_db):
        mock_db.user.find_unique.return_value = SimpleNamespace(
            id="therapist-user-1", name="Dr. T", referralCode="SAHA-1"
        )
        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            id="therapist-1", name="Dr. T", specialty="Sports", experience=5,
            rating=4.5, reviews=2,
        )
        mock_db.session.count.return_value = 0
        today = datetime.now().replace(hour=9, minute=0)

        async def sessions(**kwargs):
            where = kwargs.get("where", {})
            if "date" in where and "status" in where:
                return [
                    SimpleNamespace(
                        id="s1", time="09:00", patientId="patient-1",
                        patient=SimpleNamespace(name="Asha Rai"), address="Lalitpur",
                        type="HOME_VISIT", status="SCHEDULED", date=today, fee=1500.0,
                    )
                ]
            return []

        mock_db.session.find_many.side_effect = sessions
        mock_db.report.find_many.return_value = []
        mock_db.patientprofile.find_many.return_value = [
            SimpleNamespace(
                userId="patient-1",
                photo="/api/v1/uploads/patients/profile-1/photo-ab12.jpg",
            )
        ]
        mock_db.review.find_many.return_value = [
            SimpleNamespace(
                id="r1", patientId="patient-1", rating=5, comment="Great",
                patient=SimpleNamespace(name="Asha Rai"),
                session=SimpleNamespace(status="COMPLETED"),
            ),
            SimpleNamespace(
                id="r2", patientId="patient-1", rating=4, comment="",
                patient=SimpleNamespace(name="Asha Rai"),
                session=SimpleNamespace(status="CANCELLED"),
            ),
        ]
        return therapist_client.get("/api/v1/therapists/me/dashboard").json()

    def test_todays_schedule_shows_the_patient(self, dashboard):
        row = dashboard["todaySessions"][0]

        assert row["patientPhoto"].endswith("photo-ab12.jpg")
        assert row["patientPhotoThumb"].endswith("thumb-ab12.jpg")

    def test_a_review_on_a_real_booking_shows_the_reviewer(self, dashboard):
        by_id = {r["id"]: r for r in dashboard["recentRatings"]}

        assert by_id["r1"]["photoThumb"].endswith("thumb-ab12.jpg")

    def test_a_review_on_a_cancelled_one_does_not(self, dashboard):
        by_id = {r["id"]: r for r in dashboard["recentRatings"]}

        assert by_id["r2"]["photo"] is None

    def test_profiles_are_fetched_once_per_list_not_once_per_row(self, dashboard, mock_db):
        assert mock_db.patientprofile.find_many.await_count == 2


class TestEarningsTransactions:
    def test_a_transaction_shows_the_patient_unless_it_was_cancelled(
        self, therapist_client, mock_db
    ):
        mock_db.therapist.find_unique.return_value = _therapist_row()
        mock_db.session.find_many.return_value = [
            SimpleNamespace(id="s1", patientId="patient-1", date=NOW, time="10:00",
                            type="HOME_VISIT", fee=1500.0, status="COMPLETED"),
            SimpleNamespace(id="s2", patientId="patient-1", date=NOW, time="11:00",
                            type="HOME_VISIT", fee=1500.0, status="CANCELLED"),
        ]
        mock_db.session.count.return_value = 2
        mock_db.user.find_many.return_value = [
            SimpleNamespace(id="patient-1", name="Asha Rai", phone="9800000001")
        ]
        mock_db.patientprofile.find_many.return_value = [
            SimpleNamespace(
                userId="patient-1",
                photo="/api/v1/uploads/patients/profile-1/photo-ab12.jpg",
            )
        ]
        mock_db.payment.find_many.return_value = []

        body = therapist_client.get("/api/v1/therapist/earnings/transactions").json()

        by_id = {t["id"]: t for t in body["transactions"]}
        assert by_id["s1"]["patientPhotoThumb"].endswith("thumb-ab12.jpg")
        assert by_id["s2"]["patientPhotoThumb"] is None


class TestCoverageList:
    def test_each_therapist_carries_their_public_photo(self, client, mock_db):
        row = SimpleNamespace(
            id="therapist-1", name="Dr. Anil", specialty="Sports", city="Lalitpur",
            price=1500.0, listingType="BOOKABLE", serviceRadiusKm=10, clinic=None,
            latitude=None, longitude=None, mediaUrls=f"{LICENCE},{PHOTO}",
        )
        plain = SimpleNamespace(
            id="therapist-2", name="Dr. B", specialty="", city="", price=0.0,
            listingType="BOOKABLE", serviceRadiusKm=None, clinic=None,
            latitude=None, longitude=None, mediaUrls=None,
        )
        mock_db.therapist.find_many.return_value = [row, plain]
        mock_db.clinic.find_many.return_value = []

        body = client.get("/api/v1/coverage/therapists").json()

        by_id = {t["id"]: t for t in body["therapists"]}
        assert by_id["therapist-1"]["photo"] == PHOTO
        assert by_id["therapist-1"]["photoThumb"].endswith("/thumb-ab12.jpg")
        assert by_id["therapist-2"]["photo"] is None


class TestDeletingAnAccount:
    def test_the_photo_files_go_with_it(self, patient_client, mock_db, patient_dir):
        folder = patient_dir / "profile-1"
        folder.mkdir()
        (folder / "photo-ab12.jpg").write_bytes(b"x")
        (folder / "thumb-ab12.jpg").write_bytes(b"x")
        mock_db.patientprofile.find_unique.return_value = _profile_row()
        mock_db.therapist.find_unique.return_value = None

        res = patient_client.post("/api/v1/auth/delete-account", json={})

        assert res.status_code == 204
        assert not list(folder.iterdir()), "a deleted account must not leave a face behind"
        mock_db.user.delete.assert_awaited_once()

    def test_a_therapists_documents_are_not_photos(
        self, therapist_client, mock_db, therapist_dir
    ):
        folder = therapist_dir / "therapist-1"
        folder.mkdir()
        (folder / "photo-ab12.jpg").write_bytes(b"x")
        (folder / "thumb-ab12.jpg").write_bytes(b"x")
        (folder / "licence.pdf").write_bytes(b"%PDF-")
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.therapist.find_unique.return_value = _therapist_row()

        therapist_client.post("/api/v1/auth/delete-account", json={})

        assert sorted(p.name for p in folder.iterdir()) == ["licence.pdf"]

    def test_an_account_with_no_photo_still_deletes(self, patient_client, mock_db, patient_dir):
        mock_db.patientprofile.find_unique.return_value = None
        mock_db.therapist.find_unique.return_value = None

        res = patient_client.post("/api/v1/auth/delete-account", json={})

        assert res.status_code == 204


class TestShortName:
    def test_a_first_name_and_the_initial_of_the_last(self):
        from app.services.names import short_name

        assert short_name("Asha Rai") == "Asha R."
        assert short_name("Maya Kumari Thapa") == "Maya T."

    def test_the_initial_is_uppercased(self):
        from app.services.names import short_name

        assert short_name("asha rai") == "asha R."

    def test_one_name_stays_whole_and_none_is_a_patient(self):
        from app.services.names import short_name

        assert short_name("Asha") == "Asha"
        assert short_name("") == "Patient"
        assert short_name(None) == "Patient"
        assert short_name("   ") == "Patient"


class TestMyReviews:
    URL = "/api/v1/therapists/me/reviews"

    def _review(self, rid, name, status, rating=5, comment="Good", show_name=True):
        return SimpleNamespace(
            id=rid, patientId="patient-1", rating=rating, comment=comment, createdAt=NOW,
            tags=[], showName=show_name,
            patient=SimpleNamespace(name=name), session=SimpleNamespace(status=status),
        )

    @pytest.fixture
    def setup(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            id="therapist-1", rating=4.5,
        )
        mock_db.patientprofile.find_many.return_value = [
            SimpleNamespace(
                userId="patient-1",
                photo="/api/v1/uploads/patients/profile-1/photo-ab12.jpg",
            )
        ]
        mock_db.review.find_many.return_value = [
            self._review("r1", "Asha Rai", "COMPLETED", 5, "Thorough"),
            self._review("r2", "Maya Thapa", "CANCELLED", 3, ""),
        ]
        return therapist_client

    def test_lists_the_reviews_newest_first_with_a_short_name(self, setup, mock_db):
        body = setup.get(self.URL).json()

        assert [r["name"] for r in body["reviews"]] == ["Asha R.", "Maya T."]
        assert body["total"] == 2 and body["averageRating"] == 4.5
        assert body["reviews"][0]["stars"] == 5 and body["reviews"][0]["text"] == "Thorough"
        kwargs = mock_db.review.find_many.await_args.kwargs
        assert kwargs["order"] == [{"createdAt": "desc"}, {"id": "desc"}]

    def test_the_full_surname_is_never_sent(self, setup):
        assert "Rai" not in str(setup.get(self.URL).json())

    def test_an_anonymous_review_hides_the_name_and_the_photo(self, setup, mock_db):
        mock_db.review.find_many.return_value = [
            self._review("r1", "Sita Karki", "COMPLETED", show_name=False)
        ]

        body = setup.get(self.URL).json()

        assert body["items"][0]["displayName"] == "Verified patient"
        assert body["reviews"][0]["name"] == "Verified patient"
        assert body["reviews"][0]["photo"] is None and body["reviews"][0]["photoThumb"] is None
        assert "Sita" not in str(body)

    def test_the_reviewer_is_shown_on_a_real_booking_only(self, setup):
        by_id = {r["id"]: r for r in setup.get(self.URL).json()["reviews"]}

        assert by_id["r1"]["photoThumb"].endswith("thumb-ab12.jpg")
        assert by_id["r2"]["photoThumb"] is None

    def test_pages(self, setup, mock_db):
        setup.get(self.URL + "?skip=5&limit=10")

        kwargs = mock_db.review.find_many.await_args.kwargs
        assert kwargs["skip"] == 5 and kwargs["take"] == 11  # one more: is there a next page

    def test_a_patient_cannot_read_a_therapists_reviews(self, patient_client):
        assert patient_client.get(self.URL).status_code == 403

    def test_a_therapist_with_no_profile_is_a_404(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = None

        assert therapist_client.get(self.URL).status_code == 404

    def test_no_reviews_is_an_empty_list_not_an_error(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = SimpleNamespace(id="therapist-1", rating=0.0)
        mock_db.review.find_many.return_value = []

        body = therapist_client.get(self.URL).json()

        assert body["reviews"] == [] and body["total"] == 0 and body["averageRating"] == 0.0
        assert body["items"] == [] and body["nextCursor"] is None
        assert body["summary"]["count"] == 0

    def test_carries_the_ratings_page_next_to_the_legacy_fields(self, setup):
        body = setup.get(self.URL).json()

        assert body["summary"]["count"] == 2
        assert body["summary"]["distribution"] == {"5": 1, "4": 0, "3": 1, "2": 0, "1": 0}
        assert [i["displayName"] for i in body["items"]] == ["Asha R.", "Maya T."]
        assert [i["id"] for i in body["items"]] == [r["id"] for r in body["reviews"]]
        assert body["nextCursor"] is None

    def test_sort_and_cursor_apply_to_the_new_page(self, setup, mock_db):
        from app.services.review_rules import encode_cursor

        setup.get(self.URL + "?sort=lowest&limit=1&cursor=" + encode_cursor("lowest", "r1"))

        kwargs = mock_db.review.find_many.await_args.kwargs
        assert kwargs["order"][0] == {"rating": "asc"}
        assert kwargs["cursor"] == {"id": "r1"} and kwargs["skip"] == 1 and kwargs["take"] == 2

    def test_a_bad_cursor_is_a_400(self, setup):
        assert setup.get(self.URL + "?cursor=junk").status_code == 400

    def test_the_legacy_limit_cap_still_holds(self, setup):
        assert setup.get(self.URL + "?limit=100").status_code == 200
        assert setup.get(self.URL + "?limit=101").status_code == 422
