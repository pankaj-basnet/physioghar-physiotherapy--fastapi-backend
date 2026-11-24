"""SCRUM-150: certifications, work photos and document slots (the routes under
/therapists/me and /admin/therapists/{id}), and what the admin verdict does."""

import io
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from PIL import Image

from app.clock import nepal_today
from app.services import portfolio
from app.services.verification import update_verification

from .conftest import MOCK_THERAPIST_USER, NOW

ME = "/api/v1/therapists/me"
ADMIN = "/api/v1/admin/therapists/therapist-1"
FOLDER = "therapist-1"
PDF = b"%PDF-1.4 certificate"


def jpeg(size=(900, 700), exif=False) -> bytes:
    image = Image.new("RGB", size, (30, 140, 90))
    out = io.BytesIO()
    if exif:
        data = Image.Exif()
        data[0x010F] = "SecretCamera"  # Make
        data[0x8825] = {1: "N", 2: (27.0, 40.0, 0.0)}  # GPS block
        image.save(out, format="JPEG", exif=data)
    else:
        image.save(out, format="JPEG")
    return out.getvalue()


@pytest.fixture
def root(tmp_path):
    with patch("app.routers.therapist_portfolio.THERAPISTS_ROOT", tmp_path):
        yield tmp_path


@pytest.fixture
def db(mock_db, root):
    mock_db.therapist.find_unique.return_value = SimpleNamespace(
        id="therapist-1", userId="therapist-user-1", workPhotoConsentAt=None
    )
    mock_db.verification.find_many.return_value = []
    mock_db.therapistcertification.count.return_value = 0
    mock_db.therapistcertification.find_first.return_value = None
    mock_db.therapistworkphoto.find_many.return_value = []

    def make_certification(**kw):
        row = dict(
            id="cert-1", year=None, fileUrl=None, fileName=None, fileSize=None,
            status="Pending review", note=None, showOnPublicProfile=True,
        )
        return SimpleNamespace(**{**row, **kw["data"]})

    mock_db.therapistcertification.create.side_effect = make_certification
    mock_db.therapistworkphoto.create.side_effect = lambda **kw: SimpleNamespace(id="photo-1", **kw["data"])
    mock_db.verification.create.side_effect = lambda **kw: SimpleNamespace(
        id="doc-new", uploaded=NOW, createdAt=NOW, note=None, supersededAt=None, **kw["data"]
    )
    return mock_db


def files_in(root):
    folder = root / FOLDER
    return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []


def certification_row(**over):
    row = dict(
        id="cert-1", therapistId="therapist-1", title="Sports Rehabilitation", issuer="KU", year=2020,
        fileUrl=None, fileName=None, fileSize=None, showOnPublicProfile=True,
        status="Verified", note=None,
    )
    return SimpleNamespace(**{**row, **over})


# --- the options -----------------------------------------------------------------


class TestOptions:
    def test_lists_and_limits(self, therapist_client, db):
        body = therapist_client.get(f"{ME}/portfolio/options").json()

        assert [s["key"] for s in body["specialties"]] == [
            "Sports & post-surgery", "Neuro", "Pediatric", "Orthopaedic", "Elderly care",
        ]
        assert all(s["labelNe"] for s in body["specialties"])
        assert [l["code"] for l in body["languages"]] == ["ne", "en", "hi"]
        assert body["limits"]["workPhotosMax"] == 6

    def test_a_patient_gets_403(self, patient_client, db):
        assert patient_client.get(f"{ME}/portfolio/options").status_code == 403


# --- documents ---------------------------------------------------------------------


class TestDocumentUpload:
    def upload(self, client, slot="NMC_LICENSE", name="license.pdf", content=PDF):
        return client.post(f"{ME}/documents/{slot}", files={"file": (name, content, "application/pdf")})

    def test_the_first_upload_waits_for_review(self, therapist_client, db, root):
        response = self.upload(therapist_client)

        assert response.status_code == 201
        body = response.json()
        assert body["reviewEtaHours"] == 48
        assert body["document"]["slot"] == "NMC_LICENSE"
        assert body["document"]["status"] == "Pending review"
        data = db.verification.create.await_args.kwargs["data"]
        assert data["documentType"] == "NMC license"
        assert data["slot"] == "NMC_LICENSE"
        assert data["reportedBy"] == "Therapist"
        assert len(files_in(root)) == 1

    def test_it_never_touches_the_account(self, therapist_client, db):
        self.upload(therapist_client, "CITIZENSHIP_ID", "id.pdf")

        db.user.update.assert_not_called()
        db.therapist.update.assert_not_called()

    def test_a_replacement_takes_over_unreviewed_and_rejected_files_only(self, therapist_client, db):
        def doc(id, status, document_type="NMC license", slot="NMC_LICENSE"):
            return SimpleNamespace(
                id=id, therapistId="therapist-1", documentType=document_type, slot=slot,
                status=status, supersededAt=None, createdAt=NOW,
            )

        db.verification.find_many.side_effect = [
            [
                doc("verified", "Verified"),
                doc("waiting", "Pending review"),
                doc("rejected", "Rejected"),
                doc("other-slot", "Pending review", "Citizenship / ID", "CITIZENSHIP_ID"),
                doc("legacy", "Pending review", "Practice license", None),
            ],
            [],
        ]

        self.upload(therapist_client)

        update = db.verification.update_many.await_args.kwargs
        assert sorted(update["where"]["id"]["in"]) == ["legacy", "rejected", "waiting"]
        assert update["data"]["supersededAt"] is not None

    def test_with_nothing_to_replace_nothing_is_superseded(self, therapist_client, db):
        self.upload(therapist_client)

        db.verification.update_many.assert_not_awaited()

    def test_an_unknown_slot_is_404(self, therapist_client, db, root):
        assert self.upload(therapist_client, "PAN").status_code == 404
        assert files_in(root) == []

    def test_a_gif_is_400_and_is_not_stored(self, therapist_client, db, root):
        response = self.upload(therapist_client, name="scan.gif", content=b"GIF89a....")

        assert response.status_code == 400
        assert response.json()["detail"]["code"] == "FILE_TYPE"
        assert files_in(root) == []

    def test_a_pdf_that_is_not_a_pdf_is_400(self, therapist_client, db, root):
        response = self.upload(therapist_client, content=b"MZ not a pdf")

        assert response.status_code == 400
        assert files_in(root) == []

    def test_over_five_megabytes_is_413(self, therapist_client, db, root):
        response = self.upload(therapist_client, content=b"%PDF-" + b"0" * (5 * 1024 * 1024))

        assert response.status_code == 413
        assert response.json()["detail"]["message"] == "The file must be 5 MB or smaller"
        db.verification.create.assert_not_awaited()
        assert files_in(root) == []

    def test_a_patient_cannot_upload(self, patient_client, db):
        assert self.upload(patient_client).status_code == 403

    def test_a_therapist_without_a_profile_row_gets_404(self, therapist_client, db):
        db.therapist.find_unique.return_value = None

        assert self.upload(therapist_client).status_code == 404

    def test_an_upload_clears_files_replaced_over_30_days_ago(self, therapist_client, db, root):
        folder = root / FOLDER
        folder.mkdir()
        (folder / "old.pdf").write_bytes(PDF)
        (folder / "recent.pdf").write_bytes(PDF)
        db.verification.find_many.side_effect = [
            [],
            [SimpleNamespace(id="old", therapistId="therapist-1", documentUrl="/api/v1/uploads/therapists/therapist-1/old.pdf?name=a")],
        ]

        self.upload(therapist_client)

        cutoff = db.verification.find_many.await_args_list[1].kwargs["where"]["supersededAt"]["lt"]
        assert datetime.now(timezone.utc) - cutoff > timedelta(days=29, hours=23)
        assert not (folder / "old.pdf").exists()
        assert (folder / "recent.pdf").exists()
        assert db.verification.update.await_args.kwargs == {
            "where": {"id": "old"}, "data": {"documentUrl": None},
        }

    def test_the_sweep_cannot_leave_the_therapist_folder(self, db, root):
        outside = root.parent / "outside.pdf"
        outside.write_bytes(PDF)
        db.verification.find_many.return_value = [
            SimpleNamespace(id="bad", therapistId="therapist-1", documentUrl="/x/../../outside.pdf"),
        ]

        import asyncio

        asyncio.run(portfolio.purge_superseded_documents(db, root))

        assert outside.exists()


# --- certifications ----------------------------------------------------------------


class TestAddCertification:
    def add(self, client, **form):
        data = {"title": "Sports Rehabilitation", "issuer": "Kathmandu University", "year": "2020", **form}
        files = {"file": ("cert.pdf", PDF, "application/pdf")} if data.pop("with_file", False) else None
        return client.post(f"{ME}/certifications", data=data, files=files)

    def test_title_issuer_year_and_the_public_switch(self, therapist_client, db):
        response = self.add(therapist_client)

        assert response.status_code == 201
        body = response.json()
        assert body["title"] == "Sports Rehabilitation"
        assert body["issuer"] == "Kathmandu University"
        assert body["year"] == 2020
        assert body["showOnPublicProfile"] is True
        assert body["status"] == "Pending review"
        assert body["fileUrl"] is None

    def test_the_public_switch_can_be_off(self, therapist_client, db):
        response = self.add(therapist_client, showOnPublicProfile="false")

        assert response.json()["showOnPublicProfile"] is False

    def test_a_file_is_stored_and_listed(self, therapist_client, db, root):
        response = self.add(therapist_client, with_file=True)

        body = response.json()
        assert body["fileName"] == "cert.pdf"
        assert body["fileUrl"].startswith("/api/v1/uploads/therapists/therapist-1/")
        assert len(files_in(root)) == 1

    def test_the_year_is_optional(self, therapist_client, db):
        response = self.add(therapist_client, year="")

        assert response.status_code == 201 and response.json()["year"] is None

    @pytest.mark.parametrize("field", ["title", "issuer"])
    def test_title_and_issuer_are_required(self, therapist_client, db, field):
        response = self.add(therapist_client, **{field: "   "})

        assert response.status_code == 422
        assert response.json()["detail"]["field"] == field
        db.therapistcertification.create.assert_not_awaited()

    def test_a_title_over_120_characters_is_422(self, therapist_client, db):
        assert self.add(therapist_client, title="t" * 121).status_code == 422

    def test_contact_details_in_the_title_are_422(self, therapist_client, db):
        response = self.add(therapist_client, title="Course - mail me@clinic.com")

        assert response.json()["detail"]["code"] == "CONTACT_DETAILS"

    @pytest.mark.parametrize(
        "year", ["1949", str(nepal_today().year + 1), "twenty", "20.5"]
    )
    def test_a_year_outside_1950_to_now_is_422(self, therapist_client, db, year):
        response = self.add(therapist_client, year=year)

        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "CERT_YEAR"

    def test_the_current_year_is_allowed(self, therapist_client, db):
        assert self.add(therapist_client, year=str(nepal_today().year)).status_code == 201

    def test_the_same_certification_twice_is_409(self, therapist_client, db):
        db.therapistcertification.find_first.return_value = certification_row()

        response = self.add(therapist_client)

        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "CERT_DUPLICATE"
        where = db.therapistcertification.find_first.await_args.kwargs["where"]
        assert where["title"]["mode"] == "insensitive" and where["year"] == 2020

    def test_twenty_is_the_most(self, therapist_client, db):
        db.therapistcertification.count.return_value = 20

        assert self.add(therapist_client).status_code == 409

    def test_a_gif_certificate_is_400_and_a_big_one_413(self, therapist_client, db, root):
        small = therapist_client.post(
            f"{ME}/certifications",
            data={"title": "T", "issuer": "I"},
            files={"file": ("c.gif", b"GIF89a", "image/gif")},
        )
        big = therapist_client.post(
            f"{ME}/certifications",
            data={"title": "T", "issuer": "I"},
            files={"file": ("c.pdf", b"%PDF-" + b"0" * (5 * 1024 * 1024), "application/pdf")},
        )

        assert (small.status_code, big.status_code) == (400, 413)
        db.therapistcertification.create.assert_not_awaited()
        assert files_in(root) == []

    def test_a_patient_cannot(self, patient_client, db):
        assert patient_client.post(f"{ME}/certifications", data={"title": "T", "issuer": "I"}).status_code == 403


class TestChangeCertification:
    URL = f"{ME}/certifications/cert-1"

    @pytest.fixture(autouse=True)
    def own(self, db):
        db.therapistcertification.find_first.side_effect = lambda **kw: (
            certification_row() if kw["where"].get("id") == "cert-1" and "title" not in kw["where"] else None
        )
        db.therapistcertification.update.side_effect = lambda **kw: certification_row(**kw["data"])

    def test_a_new_title_puts_it_back_in_review(self, therapist_client, db):
        response = therapist_client.put(self.URL, data={"title": "Sports Rehab II"})

        assert response.status_code == 200
        data = db.therapistcertification.update.await_args.kwargs["data"]
        assert data == {"title": "Sports Rehab II", "status": "Pending review", "note": None}
        assert response.json()["status"] == "Pending review"

    def test_only_the_public_switch_keeps_the_status(self, therapist_client, db):
        response = therapist_client.put(self.URL, data={"showOnPublicProfile": "false"})

        assert db.therapistcertification.update.await_args.kwargs["data"] == {"showOnPublicProfile": False}
        assert response.json()["status"] == "Verified"

    def test_a_new_file_replaces_the_old_one(self, therapist_client, db, root):
        folder = root / FOLDER
        folder.mkdir()
        (folder / "old.pdf").write_bytes(PDF)
        db.therapistcertification.find_first.side_effect = lambda **kw: certification_row(
            fileUrl="/api/v1/uploads/therapists/therapist-1/old.pdf?name=a&size=3"
        )

        response = therapist_client.put(self.URL, files={"file": ("new.pdf", PDF, "application/pdf")})

        assert response.status_code == 200
        assert response.json()["fileName"] == "new.pdf"
        assert not (folder / "old.pdf").exists()
        assert len(files_in(root)) == 1

    def test_nothing_sent_changes_nothing(self, therapist_client, db):
        response = therapist_client.put(self.URL, data={"title": "Sports Rehabilitation"})

        assert response.status_code == 200
        db.therapistcertification.update.assert_not_awaited()

    def test_clear_year_removes_it(self, therapist_client, db):
        therapist_client.put(self.URL, data={"clearYear": "true"})

        assert db.therapistcertification.update.await_args.kwargs["data"]["year"] is None

    def test_another_therapists_certification_is_404(self, therapist_client, db):
        db.therapistcertification.find_first.side_effect = None
        db.therapistcertification.find_first.return_value = None

        assert therapist_client.put(f"{ME}/certifications/foreign", data={"title": "X"}).status_code == 404
        assert therapist_client.delete(f"{ME}/certifications/foreign").status_code == 404
        where = db.therapistcertification.find_first.await_args.kwargs["where"]
        assert where == {"id": "foreign", "therapistId": "therapist-1"}

    def test_editing_into_an_existing_one_is_409(self, therapist_client, db):
        db.therapistcertification.find_first.side_effect = None
        db.therapistcertification.find_first.return_value = certification_row()

        response = therapist_client.put(self.URL, data={"title": "Other course"})

        assert response.status_code == 409

    def test_delete_removes_the_row_and_the_file(self, therapist_client, db, root):
        folder = root / FOLDER
        folder.mkdir()
        (folder / "old.pdf").write_bytes(PDF)
        db.therapistcertification.find_first.side_effect = lambda **kw: certification_row(
            fileUrl="/api/v1/uploads/therapists/therapist-1/old.pdf?name=a&size=3"
        )

        response = therapist_client.delete(self.URL)

        assert response.status_code == 204
        db.therapistcertification.delete.assert_awaited_once_with(where={"id": "cert-1"})
        assert files_in(root) == []


# --- work photos -------------------------------------------------------------------


class TestWorkPhotos:
    def add(self, client, content=None, name="shop.jpg", consent="true"):
        return client.post(
            f"{ME}/work-photos",
            data={"consent": consent},
            files={"file": (name, content or jpeg(), "image/jpeg")},
        )

    def test_a_photo_is_stored_with_its_thumbnail_and_is_live(self, therapist_client, db, root):
        response = self.add(therapist_client)

        assert response.status_code == 201
        body = response.json()
        assert body["url"].startswith("/api/v1/uploads/therapists/therapist-1/work-")
        assert body["thumbUrl"] == body["url"].replace("/work-", "/work-thumb-")
        names = files_in(root)
        assert len(names) == 2 and all(n.startswith("work-") for n in names)
        assert any(n.startswith("work-thumb-") for n in names)

    def test_it_is_not_the_avatar(self, therapist_client, db):
        db.therapist.find_unique.return_value = SimpleNamespace(
            id="therapist-1", userId="therapist-user-1", workPhotoConsentAt=None
        )
        self.add(therapist_client)

        db.therapist.update.assert_awaited_once()
        assert "mediaUrls" not in db.therapist.update.await_args.kwargs["data"]

    def test_exif_and_gps_are_stripped(self, therapist_client, db, root):
        self.add(therapist_client, content=jpeg(exif=True))

        main = next(root.joinpath(FOLDER).glob("work-[0-9a-f]*.jpg"))
        with Image.open(main) as image:
            assert not image.getexif()
            assert b"SecretCamera" not in main.read_bytes()

    def test_the_first_photo_needs_the_consent_box(self, therapist_client, db, root):
        response = self.add(therapist_client, consent="false")

        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "WORK_PHOTO_CONSENT"
        assert files_in(root) == []
        db.therapistworkphoto.create.assert_not_awaited()

    def test_the_consent_is_remembered_with_the_first_photo(self, therapist_client, db):
        self.add(therapist_client)

        data = db.therapist.update.await_args.kwargs["data"]
        assert data["workPhotoConsentAt"] is not None

    def test_after_that_it_is_not_asked_again(self, therapist_client, db):
        db.therapist.find_unique.return_value = SimpleNamespace(
            id="therapist-1", userId="therapist-user-1", workPhotoConsentAt=NOW
        )

        assert self.add(therapist_client, consent="false").status_code == 201
        db.therapist.update.assert_not_awaited()

    def test_a_seventh_photo_is_409_and_leaves_no_files(self, therapist_client, db, root):
        db.therapistworkphoto.find_many.return_value = [
            SimpleNamespace(id=f"w{i}", position=i, url=f"/x/work-{i}.jpg") for i in range(6)
        ]

        response = self.add(therapist_client)

        assert response.status_code == 409
        assert response.json()["detail"]["message"] == "You can add up to 6 work photos"
        assert files_in(root) == []
        db.therapistworkphoto.create.assert_not_awaited()

    def test_the_count_is_taken_under_a_lock_on_the_therapist(self, therapist_client, db):
        self.add(therapist_client)

        sql = db.query_raw.await_args.args[0]
        assert "FOR UPDATE" in sql and '"Therapist"' in sql

    def test_the_new_photo_goes_last(self, therapist_client, db):
        db.therapistworkphoto.find_many.return_value = [
            SimpleNamespace(id="w1", position=0, url="/x/work-1.jpg"),
            SimpleNamespace(id="w2", position=4, url="/x/work-2.jpg"),
        ]

        self.add(therapist_client)

        assert db.therapistworkphoto.create.await_args.kwargs["data"]["position"] == 5

    def test_a_pdf_is_400(self, therapist_client, db, root):
        response = therapist_client.post(
            f"{ME}/work-photos",
            data={"consent": "true"},
            files={"file": ("a.pdf", PDF, "application/pdf")},
        )

        assert response.status_code == 400
        assert files_in(root) == []

    def test_an_image_that_does_not_decode_is_400(self, therapist_client, db, root):
        response = self.add(therapist_client, content=b"\xff\xd8\xff not really an image")

        assert response.status_code == 400
        assert files_in(root) == []

    def test_over_five_megabytes_is_413(self, therapist_client, db, root):
        response = self.add(therapist_client, content=b"\xff\xd8\xff" + b"0" * (5 * 1024 * 1024))

        assert response.status_code == 413
        assert files_in(root) == []

    def test_a_failed_save_removes_the_files(self, therapist_client, db, root):
        db.therapistworkphoto.create.side_effect = RuntimeError("database down")

        with pytest.raises(RuntimeError):
            self.add(therapist_client)

        assert files_in(root) == []

    def test_remove_deletes_the_row_and_both_files(self, therapist_client, db, root):
        folder = root / FOLDER
        folder.mkdir()
        (folder / "work-ab12.jpg").write_bytes(jpeg())
        (folder / "work-thumb-ab12.jpg").write_bytes(jpeg())
        (folder / "work-cd34.jpg").write_bytes(jpeg())
        db.therapistworkphoto.find_first.return_value = SimpleNamespace(
            id="w1", url="/api/v1/uploads/therapists/therapist-1/work-ab12.jpg"
        )

        response = therapist_client.delete(f"{ME}/work-photos/w1")

        assert response.status_code == 204
        db.therapistworkphoto.delete.assert_awaited_once_with(where={"id": "w1"})
        assert files_in(root) == ["work-cd34.jpg"]

    def test_removing_someone_elses_photo_is_404(self, therapist_client, db):
        db.therapistworkphoto.find_first.return_value = None

        assert therapist_client.delete(f"{ME}/work-photos/w9").status_code == 404
        where = db.therapistworkphoto.find_first.await_args.kwargs["where"]
        assert where == {"id": "w9", "therapistId": "therapist-1"}

    def test_a_patient_cannot(self, patient_client, db):
        assert self.add(patient_client).status_code == 403


# --- admin -------------------------------------------------------------------------


class TestAdmin:
    @pytest.fixture(autouse=True)
    def activity(self, db):
        with patch("app.routers.therapist_portfolio.log_admin_activity", new=AsyncMock()) as log:
            self.log = log
            yield

    def test_removing_a_work_photo(self, admin_client, db, root):
        folder = root / FOLDER
        folder.mkdir()
        (folder / "work-ab12.jpg").write_bytes(jpeg())
        (folder / "work-thumb-ab12.jpg").write_bytes(jpeg())
        db.therapistworkphoto.find_first.return_value = SimpleNamespace(
            id="w1", url="/api/v1/uploads/therapists/therapist-1/work-ab12.jpg"
        )

        response = admin_client.delete(f"{ADMIN}/work-photos/w1")

        assert response.status_code == 204
        assert files_in(root) == []
        assert self.log.await_args.args[2] == "REMOVE_WORK_PHOTO"

    def test_a_therapist_cannot_use_the_admin_routes(self, therapist_client, db):
        assert therapist_client.delete(f"{ADMIN}/work-photos/w1").status_code == 403
        assert therapist_client.get(f"{ADMIN}/portfolio").status_code == 403

    def test_a_certification_verdict(self, admin_client, db):
        db.therapistcertification.find_first.return_value = certification_row(status="Pending review")
        db.therapistcertification.update.side_effect = lambda **kw: certification_row(**kw["data"])

        response = admin_client.put(
            f"{ADMIN}/certifications/cert-1", json={"status": "Rejected", "note": " Blurry scan "}
        )

        assert response.status_code == 200
        assert response.json()["status"] == "Rejected" and response.json()["note"] == "Blurry scan"
        assert self.log.await_args.args[2] == "CERTIFICATION_VERDICT"

    def test_an_unknown_status_is_422(self, admin_client, db):
        response = admin_client.put(f"{ADMIN}/certifications/cert-1", json={"status": "Maybe"})

        assert response.status_code == 422
        db.therapistcertification.update.assert_not_awaited()

    def test_the_portfolio_view_shows_files(self, admin_client, db):
        db.therapistcertification.find_many.return_value = [
            certification_row(fileUrl="/api/v1/uploads/therapists/therapist-1/a.pdf")
        ]
        db.therapistworkphoto.find_many.return_value = [
            SimpleNamespace(id="w1", url="/x/work-ab.jpg", position=0)
        ]

        body = admin_client.get(f"{ADMIN}/portfolio").json()

        assert body["certifications"][0]["fileUrl"].endswith("a.pdf")
        assert body["workPhotos"][0]["thumbUrl"] == "/x/work-thumb-ab.jpg"

    def test_an_unknown_therapist_is_404(self, admin_client, db):
        db.therapist.find_unique.return_value = None

        assert admin_client.get(f"{ADMIN}/portfolio").status_code == 404


# --- what the admin's verdict on a document does ------------------------------------


def verified_row(slot="NMC_LICENSE", **over):
    row = dict(
        id="new", therapistId="therapist-1", documentType="NMC license", slot=slot, status="Verified",
        createdAt=NOW, uploaded=NOW, expires=None, fileName="a.pdf", fileSize=1, documentUrl="/u/a.pdf",
        note=None, severity=None, reportedBy="Therapist", phone=None, updatedAt=NOW,
        therapist=SimpleNamespace(
            id="therapist-1", name="Dr", city="K",
            user=SimpleNamespace(id="u1", status="APPROVED", phone=None, city=None, address=None),
        ),
    )
    return SimpleNamespace(**{**row, **over})


class TestVerdict:
    async def test_verifying_a_replacement_retires_the_files_it_replaces(self, mock_db):
        mock_db.verification.update.return_value = verified_row()
        older = lambda id, slot, document_type, created: SimpleNamespace(
            id=id, slot=slot, documentType=document_type, createdAt=created, supersededAt=None
        )
        mock_db.verification.find_many.return_value = [
            older("old", "NMC_LICENSE", "NMC license", NOW - timedelta(days=30)),
            older("legacy", None, "Practice license", NOW - timedelta(days=60)),
            older("other-slot", "CITIZENSHIP_ID", "Citizenship / ID", NOW - timedelta(days=30)),
            older("newer", "NMC_LICENSE", "NMC license", NOW + timedelta(days=1)),
        ]

        await update_verification(mock_db, "new", {"status": "Verified"})

        where = mock_db.verification.update_many.await_args.kwargs["where"]
        assert sorted(where["id"]["in"]) == ["legacy", "old"]
        assert mock_db.verification.find_many.await_args.kwargs["where"]["id"] == {"not": "new"}

    async def test_a_rejection_retires_nothing(self, mock_db):
        mock_db.verification.update.return_value = verified_row(status="Rejected")

        await update_verification(mock_db, "new", {"status": "Rejected", "note": "x"})

        mock_db.verification.update_many.assert_not_awaited()

    def test_the_admin_queue_hides_superseded_rows(self, admin_client, mock_db):
        mock_db.verification.find_many.return_value = []
        mock_db.verification.count.return_value = 0

        admin_client.get("/api/v1/admin/verifications")

        assert mock_db.verification.find_many.await_args.kwargs["where"]["supersededAt"] is None
        assert mock_db.verification.count.await_args.kwargs["where"]["supersededAt"] is None

    def test_the_queue_names_the_slot(self, admin_client, mock_db):
        mock_db.verification.find_many.return_value = [
            verified_row(slot=None, documentType="Educational Certificate", status="Pending review")
        ]
        mock_db.verification.count.return_value = 1

        item = admin_client.get("/api/v1/admin/verifications").json()["items"][0]

        assert item["slot"] == "EDUCATION_CERT"


class TestDocumentVerdictNotice:
    @pytest.fixture
    def tasks(self):
        with patch("app.routers.admin.notify_document_decided", new=AsyncMock()) as notice, patch(
            "app.routers.admin.send_application_rejected_email", new=AsyncMock()
        ):
            yield notice

    def put(self, admin_client, mock_db, user_status, body):
        row = verified_row(status="Pending review")
        row.therapist.user.status = user_status
        row.therapist.user.email = "t@example.com"
        row.therapist.user.name = "Dr"
        mock_db.verification.find_unique.return_value = row
        mock_db.verification.update.return_value = row
        return admin_client.put("/api/v1/admin/verifications/new", json=body)

    def test_an_approved_therapist_hears_about_a_rejected_document(self, admin_client, mock_db, tasks):
        self.put(admin_client, mock_db, "APPROVED", {"status": "Rejected", "note": "Blurry"})

        kwargs = tasks.await_args.kwargs
        assert kwargs["approved"] is False
        assert kwargs["note"] == "Blurry"
        assert kwargs["document"] == "NMC license"
        assert kwargs["user_id"] == "u1"

    def test_and_about_a_verified_one(self, admin_client, mock_db, tasks):
        self.put(admin_client, mock_db, "APPROVED", {"status": "Verified"})

        assert tasks.await_args.kwargs["approved"] is True

    def test_an_applicant_gets_the_application_messages_instead(self, admin_client, mock_db, tasks):
        self.put(admin_client, mock_db, "PENDING", {"status": "Rejected", "note": "No"})

        tasks.assert_not_awaited()


class TestAccountDeletionKeepsNoWorkPhotos:
    def test_the_photo_purge_takes_work_photos_but_not_documents(self, tmp_path):
        from app.routers.uploads import _purge_photo_files

        folder = tmp_path / FOLDER
        folder.mkdir()
        for name in ("photo-aa.jpg", "thumb-aa.jpg", "work-bb.jpg", "work-thumb-bb.jpg", "cc.pdf"):
            (folder / name).write_bytes(b"x")

        _purge_photo_files(folder, tmp_path)

        assert [p.name for p in folder.iterdir()] == ["cc.pdf"]
