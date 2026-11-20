"""SCRUM-136: what a therapist must give before an admin can verify them.

Signup and the application's submit step require a phone number, a location and
both documents (NMC license and certification), and refuse in the same words.
``GET /therapists/me/application-status`` tells a pending therapist what is on
file, how each document stands and whether the application is complete.
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import get_db, get_therapist_user
from app.routers import therapist_application_router
from app.services.phone import INVALID_PHONE_MESSAGE
from app.services.therapist_requirements import (
    CERTIFICATION,
    LOCATION,
    NMC_LICENSE,
    PHONE,
    counted_document_types,
    document_kind,
    missing_requirements,
)

from .conftest import (
    MOCK_THERAPIST_PROFILE,
    MOCK_THERAPIST_USER,
    NOW,
    THERAPIST_SIGNUP_REQUIRED,
)
from .otp_fakes import otp_row

PHONE_MSG = "A phone number is required"
LOCATION_MSG = "A location is required"
NMC_MSG = "An NMC license document is required"
CERT_MSG = "A certification document is required"

LICENSE_DOC = {"documentType": "NMC license", "url": "/api/v1/uploads/applications/s/l.pdf"}
CERT_DOC = {"documentType": "Certification", "url": "/api/v1/uploads/applications/s/c.pdf"}

URL = "/api/v1/auth/signup"


def _body(**over):
    body = {
        "name": "New Therapist",
        "email": "newtherapist@test.com",
        "password": "Secret123!",
        "role": "THERAPIST",
        "specialty": "Physiotherapy",
        **THERAPIST_SIGNUP_REQUIRED,
    }
    body.update(over)
    return {k: v for k, v in body.items() if v is not ...}


def _pending(**over):
    return SimpleNamespace(
        **{**vars(MOCK_THERAPIST_USER), "status": "PENDING", "mustChangePassword": False, **over}
    )


# --- the pure rule -----------------------------------------------------------


class TestRule:
    @pytest.mark.parametrize(
        "text,kind",
        [
            ("NMC license", NMC_LICENSE),
            ("nmc licence", NMC_LICENSE),
            ("Practice license", NMC_LICENSE),
            ("Certification", CERTIFICATION),
            ("Certificate", CERTIFICATION),
            ("Additional document", None),
            ("", None),
            (None, None),
        ],
    )
    def test_document_kind(self, text, kind):
        assert document_kind(text) == kind

    def test_nothing_missing_when_everything_is_given(self):
        assert missing_requirements(
            phone="9812345678", city="Pokhara", document_types=["NMC license", "Certification"]
        ) == []

    def test_everything_missing_is_reported_in_a_fixed_order(self):
        assert missing_requirements(phone=None, city=" ", document_types=[]) == [
            PHONE, LOCATION, NMC_LICENSE, CERTIFICATION,
        ]

    def test_two_licences_do_not_make_a_certification(self):
        assert missing_requirements(
            phone="9812345678", city="Pokhara", document_types=["NMC license", "Practice license"]
        ) == [CERTIFICATION]

    def test_rejected_and_url_less_documents_do_not_count(self):
        rows = [
            SimpleNamespace(documentType="NMC license", documentUrl="/a", status="Rejected"),
            SimpleNamespace(documentType="Certification", documentUrl="", status="Pending review"),
            SimpleNamespace(documentType="Certification", documentUrl="/c", status="Verified"),
        ]
        assert counted_document_types(rows) == ["Certification"]


# --- signup ------------------------------------------------------------------


@patch("app.routers.auth.create_therapist_signup", new_callable=AsyncMock)
@patch("app.routers.auth.send_application_received_email", new_callable=AsyncMock, return_value=True)
class TestSignupRequirements:
    @pytest.fixture(autouse=True)
    def _verified_email(self, mock_db):
        mock_db.user.find_unique.return_value = None
        mock_db.user.create.return_value = _pending()
        mock_db.emailverification.find_first.return_value = otp_row(
            email="newtherapist@test.com", purpose="signup", used=True, verifiedAt=NOW
        )

    def _refused(self, client, mock_db, body, *messages):
        response = client.post(URL, json=body)

        assert response.status_code == 400, response.text
        assert response.json()["detail"] == "; ".join(messages)
        # Nothing was written and the verified email code is still usable.
        mock_db.user.create.assert_not_awaited()
        mock_db.emailverification.update_many.assert_not_awaited()

    def test_a_complete_signup_is_created_pending_without_a_token(
        self, _email, _cts, client, mock_db
    ):
        response = client.post(URL, json=_body())

        assert response.status_code == 201, response.text
        assert response.json()["user"]["status"] == "PENDING"
        assert response.json()["access_token"] is None
        _cts.assert_awaited_once()

    def test_missing_phone(self, _email, _cts, client, mock_db):
        self._refused(client, mock_db, _body(phone=...), PHONE_MSG)

    def test_blank_phone(self, _email, _cts, client, mock_db):
        self._refused(client, mock_db, _body(phone="  "), PHONE_MSG)

    def test_a_malformed_phone_is_still_the_phone_rules_422(self, _email, _cts, client, mock_db):
        response = client.post(URL, json=_body(phone="12345"))

        assert response.status_code == 422
        assert response.json()["detail"] == INVALID_PHONE_MESSAGE

    def test_missing_location(self, _email, _cts, client, mock_db):
        self._refused(client, mock_db, _body(city=...), LOCATION_MSG)

    def test_blank_location(self, _email, _cts, client, mock_db):
        self._refused(client, mock_db, _body(city="   "), LOCATION_MSG)

    def test_missing_nmc_license(self, _email, _cts, client, mock_db):
        self._refused(client, mock_db, _body(documents=[CERT_DOC]), NMC_MSG)

    def test_missing_certification(self, _email, _cts, client, mock_db):
        self._refused(client, mock_db, _body(documents=[LICENSE_DOC]), CERT_MSG)

    def test_no_documents_at_all(self, _email, _cts, client, mock_db):
        self._refused(client, mock_db, _body(documents=[]), NMC_MSG, CERT_MSG)
        self._refused(client, mock_db, _body(documents=...), NMC_MSG, CERT_MSG)

    def test_a_document_without_a_file_does_not_count(self, _email, _cts, client, mock_db):
        blank = {"documentType": "NMC license", "url": "  "}
        self._refused(client, mock_db, _body(documents=[blank, CERT_DOC]), NMC_MSG)

    def test_every_missing_item_is_named(self, _email, _cts, client, mock_db):
        self._refused(
            client,
            mock_db,
            _body(phone=..., city=..., documents=...),
            PHONE_MSG, LOCATION_MSG, NMC_MSG, CERT_MSG,
        )

    def test_a_patient_signup_needs_none_of_it(self, _email, _cts, client, mock_db):
        mock_db.user.create.return_value = SimpleNamespace(
            **{**vars(MOCK_THERAPIST_USER), "role": "PATIENT", "status": "APPROVED",
               "email": "p@test.com", "address": None}
        )
        mock_db.emailverification.find_first.return_value = otp_row(
            email="p@test.com", purpose="signup", used=True, verifiedAt=NOW
        )

        response = client.post(
            URL,
            json={"name": "New Patient", "email": "p@test.com", "password": "Secret123!", "role": "PATIENT"},
        )

        assert response.status_code == 201, response.text


# --- application submit and status -------------------------------------------

_app = FastAPI()
_app.include_router(therapist_application_router, prefix="/api/v1")


@pytest.fixture
def api(mock_db):
    mock_db.therapistapplicationfeedback = SimpleNamespace(find_many=AsyncMock(return_value=[]))
    _app.dependency_overrides[get_db] = lambda: mock_db
    _app.dependency_overrides[get_therapist_user] = lambda: _pending()
    with TestClient(_app, raise_server_exceptions=True) as c:
        yield c
    _app.dependency_overrides.clear()


def _doc(kind="NMC license", status="Pending review", note=None, url="/u/1", id="v1"):
    return SimpleNamespace(
        id=id, therapistId="therapist-1", documentType=kind, documentUrl=url,
        fileName=f"{id}.pdf", fileSize=10, status=status, note=note,
        uploaded=datetime(2026, 11, 1, 9, 0), createdAt=datetime(2026, 11, 1, 9, 0),
    )


def _stored(mock_db, *, phone="9812345678", city="Kathmandu", docs=(), status="PENDING"):
    mock_db.user.find_unique.return_value = _pending(phone=phone, city=city, status=status)
    mock_db.therapist.find_unique.return_value = SimpleNamespace(
        **{**vars(MOCK_THERAPIST_PROFILE), "city": city, "applicationStatus": "INCOMPLETE"}
    )
    mock_db.verification.find_many.return_value = list(docs)


APPLICATION = "/api/v1/therapists/me/application"
STATUS = "/api/v1/therapists/me/application-status"


class TestSubmit:
    def test_a_complete_application_is_submitted(self, api, mock_db):
        _stored(mock_db, docs=[_doc(), _doc("Certification", id="v2")])

        response = api.put(APPLICATION, json={"personal": {"name": "Dr T"}})

        assert response.status_code == 200
        assert response.json() == {"success": True}
        assert mock_db.therapist.update.await_args.kwargs["data"] == {"applicationStatus": "SUBMITTED"}

    def test_documents_sent_with_the_request_count_and_are_stored(self, api, mock_db):
        _stored(mock_db, docs=[])

        response = api.put(
            APPLICATION,
            json={"documents": [LICENSE_DOC, {**CERT_DOC, "fileName": "c.pdf", "fileSize": 12}]},
        )

        assert response.status_code == 200, response.text
        created = [c.kwargs["data"] for c in mock_db.verification.create.await_args_list]
        assert [d["documentType"] for d in created] == ["NMC license", "Certification"]
        assert created[1]["documentUrl"] == CERT_DOC["url"]
        assert created[1]["fileName"] == "c.pdf" and created[1]["fileSize"] == 12
        assert {d["status"] for d in created} == {"Pending review"}
        assert {d["therapistId"] for d in created} == {"therapist-1"}

    def test_a_replacement_for_a_rejected_document_is_accepted(self, api, mock_db):
        _stored(mock_db, docs=[_doc(status="Rejected"), _doc("Certification", id="v2")])

        response = api.put(APPLICATION, json={"documents": [LICENSE_DOC]})

        assert response.status_code == 200, response.text
        assert mock_db.verification.create.await_count == 1

    def test_a_document_without_a_file_does_not_count(self, api, mock_db):
        _stored(mock_db, docs=[_doc()])

        response = api.put(
            APPLICATION, json={"documents": [{"documentType": "Certification"}]}
        )

        assert response.status_code == 400
        assert response.json()["detail"] == CERT_MSG
        mock_db.verification.create.assert_not_awaited()

    def test_no_documents_is_refused_and_nothing_is_written(self, api, mock_db):
        _stored(mock_db, docs=[])

        response = api.put(APPLICATION, json={"personal": {"name": "Dr T"}})

        assert response.status_code == 400
        assert response.json()["detail"] == f"{NMC_MSG}; {CERT_MSG}"
        mock_db.therapist.update.assert_not_awaited()
        mock_db.user.update.assert_not_awaited()

    def test_one_document_short(self, api, mock_db):
        _stored(mock_db, docs=[_doc()])

        response = api.put(APPLICATION, json={})

        assert response.status_code == 400
        assert response.json()["detail"] == CERT_MSG
        mock_db.therapist.update.assert_not_awaited()

    def test_a_rejected_document_has_to_be_replaced(self, api, mock_db):
        _stored(mock_db, docs=[_doc(status="Rejected"), _doc("Certification", id="v2")])

        response = api.put(APPLICATION, json={})

        assert response.status_code == 400
        assert response.json()["detail"] == NMC_MSG

    def test_no_phone_on_file_or_in_the_request(self, api, mock_db):
        _stored(mock_db, phone=None, docs=[_doc(), _doc("Certification", id="v2")])

        response = api.put(APPLICATION, json={"personal": {"name": "Dr T"}})

        assert response.status_code == 400
        assert response.json()["detail"] == PHONE_MSG

    def test_the_request_can_supply_the_phone_and_the_city(self, api, mock_db):
        _stored(mock_db, phone=None, city="", docs=[_doc(), _doc("Certification", id="v2")])
        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            **{**vars(MOCK_THERAPIST_PROFILE), "city": "", "applicationStatus": "INCOMPLETE"}
        )
        mock_db.user.find_unique.return_value = _pending(phone=None, phoneE164=None, city=None)
        mock_db.user.update.return_value = _pending()

        response = api.put(
            APPLICATION, json={"personal": {"phone": "9812345678", "city": "Pokhara"}}
        )

        assert response.status_code == 200, response.text
        assert mock_db.therapist.update.await_args_list[0].kwargs["data"] == {"city": "Pokhara"}

    def test_no_location_on_file_or_in_the_request(self, api, mock_db):
        _stored(mock_db, city="", docs=[_doc(), _doc("Certification", id="v2")])
        mock_db.therapist.find_unique.return_value = SimpleNamespace(
            **{**vars(MOCK_THERAPIST_PROFILE), "city": "", "applicationStatus": "INCOMPLETE"}
        )
        mock_db.user.find_unique.return_value = _pending(city=None)

        response = api.put(APPLICATION, json={})

        assert response.status_code == 400
        assert response.json()["detail"] == LOCATION_MSG

    def test_a_bad_phone_is_the_phone_rules_422_not_a_missing_phone(self, api, mock_db):
        _stored(mock_db, docs=[_doc(), _doc("Certification", id="v2")])

        response = api.put(APPLICATION, json={"personal": {"phone": "123"}})

        assert response.status_code == 422
        assert response.json()["detail"] == INVALID_PHONE_MESSAGE


class TestStatus:
    def test_a_pending_therapist_sees_status_documents_and_what_is_missing(self, api, mock_db):
        _stored(mock_db, docs=[_doc(status="Pending review")])

        response = api.get(STATUS)

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "INCOMPLETE"
        assert body["verificationStatus"] == "PENDING"
        assert body["isComplete"] is False
        assert body["missing"] == [CERTIFICATION]
        assert body["missingMessages"] == [CERT_MSG]
        assert body["note"] is None
        assert body["feedback"] == []
        [doc] = body["documents"]
        assert doc["documentType"] == "NMC license"
        assert doc["status"] == "Pending review"
        assert doc["fileName"] == "v1.pdf"
        assert doc["uploadedAt"] == "2026-11-01T09:00:00"

    def test_a_complete_application_says_so(self, api, mock_db):
        _stored(mock_db, docs=[_doc(), _doc("Certification", status="Verified", id="v2")])

        body = api.get(STATUS).json()

        assert body["isComplete"] is True
        assert body["missing"] == []
        assert [d["status"] for d in body["documents"]] == ["Pending review", "Verified"]

    def test_the_admins_rejection_note_and_feedback_are_carried(self, api, mock_db):
        _stored(
            mock_db,
            status="REJECTED",
            docs=[
                _doc(status="Rejected", note="Licence photo is blurry", id="v1"),
                _doc("Certification", status="Rejected", note="", id="v2"),
            ],
        )
        mock_db.therapistapplicationfeedback.find_many.return_value = [
            SimpleNamespace(section="documents", message="Upload a clearer scan")
        ]

        body = api.get(STATUS).json()

        assert body["verificationStatus"] == "REJECTED"
        assert body["note"] == "Licence photo is blurry"
        assert body["feedback"] == [{"section": "documents", "message": "Upload a clearer scan"}]
        assert body["isComplete"] is False
        assert body["missing"] == [NMC_LICENSE, CERTIFICATION]

    def test_approval_flips_the_verification_status(self, api, mock_db):
        _stored(mock_db, docs=[_doc(status="Verified"), _doc("Certification", status="Verified", id="v2")])
        mock_db.user.find_unique.return_value = _pending(status="APPROVED")

        assert api.get(STATUS).json()["verificationStatus"] == "APPROVED"

    def test_without_a_therapist_row_it_is_incomplete_with_defaults(self, api, mock_db):
        mock_db.user.find_unique.return_value = _pending(phone=None, city=None)
        mock_db.therapist.find_unique.return_value = None

        body = api.get(STATUS).json()

        assert body["status"] == "INCOMPLETE"
        assert body["verificationStatus"] == "PENDING"
        assert body["documents"] == []
        assert body["isComplete"] is False
        assert body["missing"] == [PHONE, LOCATION, NMC_LICENSE, CERTIFICATION]
