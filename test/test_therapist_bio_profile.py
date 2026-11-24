"""SCRUM-150: bio fields on the therapist profile (PUT/GET /therapists/me/profile
and the public profile)."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from .conftest import MOCK_THERAPIST_USER, NOW

URL = "/api/v1/therapists/me/profile"


def therapist_row(**over):
    fields = dict(
        id="therapist-1",
        userId="therapist-user-1",
        name="Dr. Anisha Shrestha",
        specialty="Neuro",
        specialties=["Neuro"],
        languages=["ne"],
        headline=None,
        city="Lalitpur",
        gender="Female",
        licenseNumber=None,
        rating=4.9,
        reviews=110,
        price=1500.0,
        experience=11,
        bio="Former national team physio.",
        mediaUrls=None,
        listingType="BOOKABLE",
        clinic=None,
        latitude=None,
        longitude=None,
        serviceRadiusKm=None,
        workPhotoConsentAt=None,
        createdAt=NOW,
        updatedAt=NOW,
    )
    return SimpleNamespace(**{**fields, **over})


@pytest.fixture
def db(mock_db):
    state = {"user": MOCK_THERAPIST_USER, "row": therapist_row()}
    mock_db.user.find_unique.side_effect = lambda **kw: state["user"]
    mock_db.therapist.find_unique.side_effect = lambda **kw: state["row"]
    mock_db.verification.find_many.return_value = []
    mock_db.therapistcertification.find_many.return_value = []
    mock_db.therapistworkphoto.find_many.return_value = []

    async def update_therapist(**kw):
        state["row"] = therapist_row(**{**vars(state["row"]), **kw["data"]})
        return state["row"]

    mock_db.therapist.update.side_effect = update_therapist
    mock_db.state = state
    return mock_db


def saved(db):
    return db.therapist.update.await_args.kwargs["data"]


class TestWritingTheBio:
    def test_headline_specialties_languages_and_bio_are_saved(self, therapist_client, db):
        response = therapist_client.put(
            URL,
            json={
                "headline": "Sports & post-surgery physiotherapist",
                "specialties": ["Sports & post-surgery", "Neuro"],
                "languages": ["ne", "en"],
                "bio": "Eleven years with athletes.",
            },
        )

        assert response.status_code == 200
        data = saved(db)
        assert data["headline"] == "Sports & post-surgery physiotherapist"
        assert data["specialties"] == ["Sports & post-surgery", "Neuro"]
        assert data["specialty"] == "Sports & post-surgery"
        assert data["languages"] == ["ne", "en"]
        body = response.json()
        assert body["headline"] == "Sports & post-surgery physiotherapist"
        assert body["specialties"] == ["Sports & post-surgery", "Neuro"]
        assert body["languages"] == ["ne", "en"]

    def test_the_user_row_follows_the_primary_specialty(self, therapist_client, db):
        therapist_client.put(URL, json={"specialties": ["Pediatric", "Neuro"]})

        assert db.user.update.await_args.kwargs["data"]["specialty"] == "Pediatric"

    def test_bio_501_is_422_and_nothing_is_written(self, therapist_client, db):
        response = therapist_client.put(URL, json={"bio": "a" * 501})

        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "BIO_TOO_LONG"
        db.therapist.update.assert_not_awaited()

    def test_bio_with_a_phone_number_is_422(self, therapist_client, db):
        response = therapist_client.put(URL, json={"bio": "Call 9841234567 for a cheaper visit"})

        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "CONTACT_DETAILS"
        db.therapist.update.assert_not_awaited()

    def test_an_empty_specialty_list_is_422(self, therapist_client, db):
        response = therapist_client.put(URL, json={"specialties": []})

        assert response.status_code == 422
        assert response.json()["detail"]["message"] == "Add at least one specialization."
        db.therapist.update.assert_not_awaited()

    def test_an_unknown_language_is_422(self, therapist_client, db):
        assert therapist_client.put(URL, json={"languages": ["fr"]}).status_code == 422

    @pytest.mark.parametrize("years", [-1, 61])
    def test_experience_out_of_range_is_422(self, therapist_client, db, years):
        assert therapist_client.put(URL, json={"experience": years}).status_code == 422
        db.therapist.update.assert_not_awaited()

    def test_experience_60_is_fine(self, therapist_client, db):
        assert therapist_client.put(URL, json={"experience": 60}).status_code == 200

    def test_the_legacy_specialty_field_still_works(self, therapist_client, db):
        response = therapist_client.put(URL, json={"specialty": "Musculoskeletal"})

        assert response.status_code == 200
        data = saved(db)
        assert data["specialty"] == "Musculoskeletal"
        assert data["specialties"] == ["Musculoskeletal"]

    def test_an_empty_headline_clears_it(self, therapist_client, db):
        db.state["row"] = therapist_row(headline="Old headline")

        response = therapist_client.put(URL, json={"headline": ""})

        assert saved(db)["headline"] is None
        assert response.json()["headline"] is None

    def test_a_write_without_the_new_fields_leaves_them_alone(self, therapist_client, db):
        therapist_client.put(URL, json={"gender": "Female"})

        data = saved(db)
        assert not {"headline", "specialties", "languages", "specialty"} & data.keys()

    def test_the_payload_is_not_logged(self, therapist_client, db, caplog):
        with caplog.at_level("DEBUG"):
            therapist_client.put(URL, json={"bio": "Secret bio text", "dob": "1990-01-01"})

        assert "Secret bio text" not in caplog.text
        assert "1990-01-01" not in caplog.text


class TestNameChange:
    def test_a_verified_therapist_renaming_themselves_alerts_an_admin(self, therapist_client, db):
        with patch("app.services.notification.log_admin_notification", new=AsyncMock()) as alert:
            response = therapist_client.put(URL, json={"name": "Dr. Anisha K. Shrestha"})

        assert response.status_code == 200
        alert.assert_awaited_once()
        message = alert.await_args.kwargs["message"]
        assert "Dr. Anisha Shrestha" in message and "Dr. Anisha K. Shrestha" in message
        assert alert.await_args.kwargs["action_id"] == "therapist-1"

    def test_an_unchanged_name_alerts_nobody(self, therapist_client, db):
        with patch("app.services.notification.log_admin_notification", new=AsyncMock()) as alert:
            therapist_client.put(URL, json={"name": "Dr. Anisha Shrestha"})

        alert.assert_not_awaited()

    def test_a_pending_applicant_may_rename_without_noise(self, therapist_client, db):
        db.state["user"] = SimpleNamespace(**{**vars(MOCK_THERAPIST_USER), "status": "PENDING"})

        with patch("app.services.notification.log_admin_notification", new=AsyncMock()) as alert:
            therapist_client.put(URL, json={"name": "Anisha S."})

        alert.assert_not_awaited()


class TestReadingTheProfile:
    def test_the_profile_carries_the_portfolio(self, therapist_client, db):
        db.state["row"] = therapist_row(headline="Physio", specialties=["Neuro", "Pediatric"], languages=["ne", "en"])
        db.therapistcertification.find_many.return_value = [
            SimpleNamespace(
                id="c1", title="Manual Therapy Course", issuer="KU", year=2018, fileUrl=None,
                fileName=None, fileSize=None, showOnPublicProfile=True, status="Pending review", note=None,
            )
        ]
        db.therapistworkphoto.find_many.return_value = [
            SimpleNamespace(id="w1", url="/api/v1/uploads/therapists/therapist-1/work-ab.jpg", position=0)
        ]

        body = therapist_client.get(URL).json()

        assert body["headline"] == "Physio"
        assert body["specialties"] == ["Neuro", "Pediatric"]
        assert body["languages"] == ["ne", "en"]
        assert body["certifications"][0]["title"] == "Manual Therapy Course"
        assert body["workPhotos"][0]["thumbUrl"].endswith("/work-thumb-ab.jpg")
        assert body["limits"]["bioMax"] == 500
        assert body["limits"]["fileMaxBytes"] == 5 * 1024 * 1024
        assert [s["slot"] for s in body["documentSlots"]] == [
            "NMC_LICENSE", "CITIZENSHIP_ID", "EDUCATION_CERT", "EXPERIENCE_CERT",
        ]
        assert [s["required"] for s in body["documentSlots"]] == [True, True, True, False]
        assert body["workPhotoConsent"] is False

    def test_a_therapist_who_predates_the_columns_still_reads_cleanly(self, therapist_client, db):
        db.state["row"] = therapist_row(specialties=[], languages=[], headline=None)

        body = therapist_client.get(URL).json()

        assert body["specialties"] == ["Neuro"]
        assert body["languages"] == []
        assert body["certifications"] == [] and body["workPhotos"] == []
        assert all(s["document"] is None for s in body["documentSlots"])

    def test_existing_documents_fill_their_slots_without_a_stored_slot(self, therapist_client, db):
        def doc(id, document_type, status, created, superseded=None):
            return SimpleNamespace(
                id=id, documentType=document_type, documentUrl=f"/u/{id}.pdf", fileName=f"{id}.pdf",
                fileSize=10, status=status, note=None, uploaded=created, createdAt=created,
                slot=None, supersededAt=superseded,
            )

        from datetime import timedelta

        db.verification.find_many.return_value = [
            doc("new-lic", "NMC license", "Pending review", NOW + timedelta(days=2)),
            doc("old-lic", "NMC license", "Verified", NOW),
            doc("cert", "Certification", "Verified", NOW),
            doc("gone", "Certification", "Verified", NOW - timedelta(days=9), superseded=NOW),
        ]

        body = therapist_client.get(URL).json()
        slots = {s["slot"]: s for s in body["documentSlots"]}

        assert slots["NMC_LICENSE"]["document"]["id"] == "new-lic"
        assert slots["NMC_LICENSE"]["document"]["status"] == "Pending review"
        assert slots["NMC_LICENSE"]["activeDocument"]["id"] == "old-lic"
        assert slots["EDUCATION_CERT"]["document"]["id"] == "cert"
        assert slots["CITIZENSHIP_ID"]["document"] is None
        assert "gone" not in [d["id"] for d in body["documents"]]


class TestPublicProfile:
    @pytest.fixture
    def public(self, db):
        db.state["row"] = therapist_row(
            headline="Sports physio", specialties=["Neuro", "Pediatric"], languages=["ne", "en"]
        )
        db.setting.find_unique.return_value = None
        db.therapistcertification.find_many.return_value = [
            SimpleNamespace(id="c1", title="Manual Therapy Course", issuer="KU", year=2018, status="Verified"),
            SimpleNamespace(id="c2", title="Sports Rehab", issuer="WHO", year=2020, status="Pending review"),
        ]
        db.therapistworkphoto.find_many.return_value = [
            SimpleNamespace(id="w1", url="/api/v1/uploads/therapists/therapist-1/work-ab.jpg", position=0)
        ]
        return db

    def test_a_patient_sees_headline_languages_certifications_and_photos(self, patient_client, public):
        body = patient_client.get("/api/v1/therapists/therapist-1").json()

        assert body["headline"] == "Sports physio"
        assert body["specialties"] == ["Neuro", "Pediatric"]
        assert body["languages"] == ["ne", "en"]
        assert body["verified"] is True
        assert [(c["title"], c["verified"]) for c in body["certifications"]] == [
            ("Manual Therapy Course", True),
            ("Sports Rehab", False),
        ]
        assert body["workPhotos"][0]["url"].endswith("/work-ab.jpg")

    def test_only_certifications_marked_public_are_asked_for(self, patient_client, public):
        patient_client.get("/api/v1/therapists/therapist-1")

        where = public.therapistcertification.find_many.await_args.kwargs["where"]
        assert where == {"therapistId": "therapist-1", "showOnPublicProfile": True}

    def test_no_certification_file_is_ever_public(self, patient_client, public):
        body = patient_client.get("/api/v1/therapists/therapist-1").json()

        for cert in body["certifications"]:
            assert set(cert) == {"id", "title", "issuer", "year", "verified"}
        assert "mediaUrls" not in body and "documents" not in body

    def test_a_listing_carries_the_columns_but_not_the_extras(self, client, public):
        public.therapist.find_many.return_value = [public.state["row"]]
        public.therapist.count.return_value = 1

        item = client.get("/api/v1/therapists").json()["therapists"][0]

        assert item["headline"] == "Sports physio"
        assert item["languages"] == ["ne", "en"]
        assert item["verified"] is None
        assert item["certifications"] == [] and item["workPhotos"] == []
        public.therapistcertification.find_many.assert_not_awaited()


class TestErrorEnvelope:
    """In production every error is wrapped; the apps read ``detail.message``,
    ``detail.code`` and ``detail.field`` (and the top-level ``message``)."""

    @pytest.fixture
    def prod_client(self, db):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from app import get_current_user_lenient, get_db
        from app.exceptions import register_exception_handlers
        from app.routers import therapists_router

        app = FastAPI()
        register_exception_handlers(app)
        app.include_router(therapists_router, prefix="/api/v1")
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user_lenient] = lambda: MOCK_THERAPIST_USER
        return TestClient(app)

    def test_a_rule_failure_keeps_its_code_and_field(self, prod_client):
        response = prod_client.put(URL, json={"bio": "a" * 501})

        body = response.json()
        assert response.status_code == 422
        assert body["message"] == "Keep your bio to 500 characters."
        assert body["detail"] == {
            "message": "Keep your bio to 500 characters.",
            "code": "BIO_TOO_LONG",
            "field": "bio",
        }

    def test_a_shape_failure_lists_the_field(self, prod_client):
        response = prod_client.put(URL, json={"experience": 99})

        assert response.status_code == 422
        assert response.json()["errors"][0]["field"].endswith("experience")
