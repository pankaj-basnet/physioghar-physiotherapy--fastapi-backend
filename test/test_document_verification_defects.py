"""SCRUM-150: defects in how therapist documents are judged and served.

* one document verdict must never lock out a therapist who is already approved;
* the required "Certification" document is not any type containing "certif";
* a therapist's document files are readable only by their owner and admins.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.services.therapist_requirements import (
    CERTIFICATION,
    NMC_LICENSE,
    document_kind,
    missing_requirements,
)
from test.conftest import MOCK_THERAPIST_USER, NOW


# --- document_kind ------------------------------------------------------------


@pytest.mark.parametrize(
    "text,kind",
    [
        ("Certification", CERTIFICATION),
        ("certificate", CERTIFICATION),
        ("Degree Certificate", CERTIFICATION),
        ("Educational Certificate", CERTIFICATION),
        ("  educational   certificate ", CERTIFICATION),
        ("Experience Certificate", None),
        ("Certificate of Good Standing", None),
        ("Citizenship / ID", None),
        ("NMC license", NMC_LICENSE),
        ("Professional License", NMC_LICENSE),
    ],
)
def test_certification_is_an_exact_type_not_a_substring(text, kind):
    assert document_kind(text) == kind


def test_an_experience_certificate_does_not_satisfy_the_certification_requirement():
    assert missing_requirements(
        phone="9812345678",
        city="Pokhara",
        document_types=["NMC license", "Experience Certificate"],
    ) == [CERTIFICATION]


# --- update_verification ------------------------------------------------------


def _verification(user_status):
    return SimpleNamespace(
        id="ver-1",
        therapistId="therapist-1",
        therapist=SimpleNamespace(
            id="therapist-1",
            name="Dr. Therapist",
            user=SimpleNamespace(
                id="therapist-user-1",
                name="Dr. Therapist",
                email="therapist@test.com",
                phone="9800000002",
                status=user_status,
                mustChangePassword=False,
            ),
        ),
        documentType="NMC license",
        documentUrl="/api/v1/uploads/therapists/therapist-1/a.pdf",
        fileName="a.pdf",
        fileSize=10,
        uploaded=NOW,
        expires=None,
        status="Pending review",
        note=None,
        severity=None,
        reportedBy="Therapist",
        phone=None,
        createdAt=NOW,
        updatedAt=NOW,
    )


@pytest.fixture
def mail():
    with patch("app.routers.admin.send_application_rejected_email", new=AsyncMock()) as rejected, patch(
        "app.routers.admin.notify_application_decided", new=AsyncMock()
    ) as decided, patch("app.routers.admin.send_account_verified_email", new=AsyncMock()) as verified:
        yield SimpleNamespace(rejected=rejected, decided=decided, verified=verified)


class TestVerdictOnApprovedTherapist:
    def _put(self, admin_client, mock_db, user_status, body):
        row = _verification(user_status)
        mock_db.verification.find_unique.return_value = row
        mock_db.verification.update.return_value = row
        return admin_client.put("/api/v1/admin/verifications/ver-1", json=body)

    def test_rejecting_one_document_keeps_an_approved_therapist_approved(
        self, admin_client, mock_db, mail
    ):
        response = self._put(
            admin_client, mock_db, "APPROVED", {"status": "Rejected", "note": "Blurry"}
        )

        assert response.status_code == 200
        mock_db.user.update.assert_not_called()
        mock_db.therapist.update.assert_not_called()

    def test_rejecting_a_replacement_sends_no_application_rejected_message(
        self, admin_client, mock_db, mail
    ):
        self._put(admin_client, mock_db, "APPROVED", {"status": "Rejected", "note": "Blurry"})

        mail.rejected.assert_not_called()
        mail.decided.assert_not_called()

    def test_verifying_a_document_of_an_approved_therapist_changes_no_account_state(
        self, admin_client, mock_db, mail
    ):
        response = self._put(admin_client, mock_db, "APPROVED", {"status": "Verified"})

        assert response.status_code == 200
        mock_db.user.update.assert_not_called()
        mock_db.therapist.update.assert_not_called()
        mail.verified.assert_not_called()

    def test_the_first_application_review_still_decides_the_account(
        self, admin_client, mock_db, mail
    ):
        self._put(admin_client, mock_db, "PENDING", {"status": "Rejected", "note": "No"})

        mock_db.user.update.assert_called_once_with(
            where={"id": "therapist-user-1"}, data={"status": "REJECTED"}
        )
        mail.rejected.assert_called_once()

    def test_a_rejected_applicant_is_approved_by_a_verified_document(
        self, admin_client, mock_db, mail
    ):
        self._put(admin_client, mock_db, "REJECTED", {"status": "Verified"})

        mock_db.user.update.assert_called_once_with(
            where={"id": "therapist-user-1"}, data={"status": "APPROVED"}
        )


# --- who may read a therapist's files ------------------------------------------


@pytest.fixture
def therapist_files(tmp_path):
    folder = tmp_path / "therapist-1"
    folder.mkdir()
    (folder / "0123456789abcdef.pdf").write_bytes(b"%PDF-1.4 citizenship")
    (folder / "photo-abc123.jpg").write_bytes(b"\xff\xd8\xff photo")
    (folder / "thumb-abc123.jpg").write_bytes(b"\xff\xd8\xff thumb")
    with patch("app.routers.uploads.THERAPISTS_ROOT", tmp_path):
        yield tmp_path


def _own_profile(mock_db, user_id="therapist-user-1"):
    mock_db.therapist.find_unique.return_value = SimpleNamespace(id="therapist-1", userId=user_id)


DOCUMENT = "/api/v1/uploads/therapists/therapist-1/0123456789abcdef.pdf"
PHOTO = "/api/v1/uploads/therapists/therapist-1/photo-abc123.jpg"
THUMB = "/api/v1/uploads/therapists/therapist-1/thumb-abc123.jpg"


class TestServeTherapistFile:
    def test_the_owner_reads_their_document(self, therapist_client, mock_db, therapist_files):
        _own_profile(mock_db)

        assert therapist_client.get(DOCUMENT).status_code == 200

    def test_another_therapist_cannot_read_it(self, therapist_client, mock_db, therapist_files):
        _own_profile(mock_db, user_id="someone-else")

        assert therapist_client.get(DOCUMENT).status_code == 403

    def test_a_patient_cannot_read_it(self, patient_client, mock_db, therapist_files):
        _own_profile(mock_db)

        assert patient_client.get(DOCUMENT).status_code == 403

    def test_an_admin_reads_it(self, admin_client, mock_db, therapist_files):
        _own_profile(mock_db)

        assert admin_client.get(DOCUMENT).status_code == 200

    def test_a_document_of_an_unknown_therapist_is_refused(
        self, therapist_client, mock_db, therapist_files
    ):
        mock_db.therapist.find_unique.return_value = None

        assert therapist_client.get(DOCUMENT).status_code == 403

    @pytest.mark.parametrize("url", [PHOTO, THUMB])
    def test_any_signed_in_user_sees_the_profile_photo(
        self, patient_client, mock_db, therapist_files, url
    ):
        mock_db.therapist.find_unique.return_value = None

        assert patient_client.get(url).status_code == 200

    def test_refusal_does_not_reveal_whether_the_file_exists(
        self, patient_client, mock_db, therapist_files
    ):
        _own_profile(mock_db)
        missing = "/api/v1/uploads/therapists/therapist-1/ffffffffffffffff.pdf"

        assert patient_client.get(missing).status_code == 403
