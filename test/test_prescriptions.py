"""Prescriptions attached to a booking are medical records: who can upload one,
which can be attached to a booking, and who can open it afterwards."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.routers import uploads
from app.services.prescriptions import is_own_prescription_url, prescription_url

from .conftest import MOCK_PATIENT, MOCK_THERAPIST_USER

PDF = b"%PDF-1.4 test"
NAME = "a" * 32 + ".pdf"


@pytest.fixture(autouse=True)
def prescriptions_root(tmp_path, monkeypatch):
    monkeypatch.setattr(uploads, "PRESCRIPTIONS_ROOT", tmp_path)
    return tmp_path


def _upload(client, name="rx.pdf", content=PDF):
    return client.post(
        "/api/v1/uploads/prescriptions",
        files={"file": (name, content, "application/octet-stream")},
    )


class TestOwnership:
    def test_own_upload_is_accepted(self):
        assert is_own_prescription_url(prescription_url("u1", NAME), "u1")

    @pytest.mark.parametrize(
        "url",
        [
            prescription_url("u2", NAME),
            prescription_url("u1", "../u2/" + NAME),
            prescription_url("u1", "a" * 32 + ".exe"),
            "https://evil.example/" + NAME,
        ],
    )
    def test_anything_else_is_refused(self, url):
        assert not is_own_prescription_url(url, "u1")


class TestUpload:
    def test_patient_gets_a_link_under_their_own_id(self, patient_client):
        res = _upload(patient_client)

        assert res.status_code == 200
        assert is_own_prescription_url(res.json()["url"], MOCK_PATIENT.id)
        assert res.json()["fileName"] == "rx.pdf"

    def test_therapist_cannot_upload(self, therapist_client):
        assert _upload(therapist_client).status_code == 403

    def test_disallowed_type_is_refused(self, patient_client):
        assert _upload(patient_client, name="rx.gif", content=b"GIF89a").status_code == 400

    def test_over_five_megabytes_is_refused(self, patient_client):
        big = PDF + b"0" * (5 * 1024 * 1024)
        assert _upload(patient_client, content=big).status_code == 413

    def test_content_must_match_the_extension(self, patient_client):
        assert _upload(patient_client, content=b"not a pdf").status_code == 400


class TestServing:
    def _store(self, root, owner):
        (root / owner).mkdir()
        (root / owner / NAME).write_bytes(PDF)
        return f"/api/v1/uploads/prescriptions/{owner}/{NAME}"

    def test_owner_can_open_it(self, patient_client, prescriptions_root):
        url = self._store(prescriptions_root, MOCK_PATIENT.id)
        assert patient_client.get(url).status_code == 200

    def test_another_patient_cannot(self, patient_client, prescriptions_root):
        url = self._store(prescriptions_root, "someone-else")
        assert patient_client.get(url).status_code == 403

    def test_admin_can_open_it(self, admin_client, prescriptions_root):
        url = self._store(prescriptions_root, "someone-else")
        assert admin_client.get(url).status_code == 200

    def _therapist(self, mock_db, session):
        mock_db.therapist.find_unique = AsyncMock(
            return_value=SimpleNamespace(id="t1", userId=MOCK_THERAPIST_USER.id)
        )
        mock_db.session.find_first = AsyncMock(return_value=session)

    def test_booked_therapist_can_open_it(self, therapist_client, mock_db, prescriptions_root):
        url = self._store(prescriptions_root, "p1")
        self._therapist(mock_db, SimpleNamespace(status="SCHEDULED"))
        assert therapist_client.get(url).status_code == 200

    def test_unrelated_therapist_cannot(self, therapist_client, mock_db, prescriptions_root):
        url = self._store(prescriptions_root, "p1")
        self._therapist(mock_db, None)
        assert therapist_client.get(url).status_code == 403

    def test_unpaid_hold_does_not_grant_access(self, therapist_client, mock_db, prescriptions_root):
        url = self._store(prescriptions_root, "p1")
        self._therapist(mock_db, SimpleNamespace(status="PENDING_HOLD"))
        assert therapist_client.get(url).status_code == 403


class TestBooking:
    def test_another_patients_prescription_is_refused(self, patient_client):
        from .test_payments import BOOKING_PROCESS_DATA

        res = patient_client.post(
            "/api/v1/payments/process",
            json={**BOOKING_PROCESS_DATA, "prescriptionUrl": prescription_url("other", NAME)},
        )
        assert res.status_code == 400
