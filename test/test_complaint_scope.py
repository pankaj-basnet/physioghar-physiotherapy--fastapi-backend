"""The complaint list and the complaint author are decided by the token.

`/admin/complaints` sits under the admin prefix but is deliberately open to
every signed-in user: the patient and therapist dashboards each have a "my
complaints" page. The scoping was a `complainantId` query parameter, which is
to say there was no scoping -- drop it and the response was every complaint in
the system. Complainant name, accused name, category, full description. A
therapist could read the complaint filed against them and learn which patient
filed it.

`POST` had the mirror of the same bug: `complainantId` and `complainantName`
came from the request body and were written through, so anyone could file a
fabricated safety complaint under a real person's name.

These pin both halves, including the parts that must keep working: an admin
still sees everything and can still record a complaint on someone's behalf.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from .conftest import MOCK_ADMIN, MOCK_PATIENT, MOCK_THERAPIST_USER

NOW = "2026-01-01T00:00:00+00:00"


def _complaint(**over):
    base = dict(
        id="c-1",
        type="therapist",
        complainantId=MOCK_PATIENT.id,
        complainantName=MOCK_PATIENT.name,
        againstId="therapist-1",
        againstName="Dr Someone",
        bookingId=None,
        category="Safety concern",
        priority="Normal",
        status="Open",
        description="...",
        evidenceUrls=None,
        preferredOutcome=None,
        resolution=None,
        assignedTo=None,
        createdAt=NOW,
        updatedAt=NOW,
    )
    base.update(over)
    return SimpleNamespace(**base)


@pytest.fixture
def stub_list(mock_db):
    """Captures the `where` the service actually queried with."""
    seen = {}

    async def find_many(**kwargs):
        seen["where"] = kwargs.get("where")
        return []

    async def count(**kwargs):
        return 0

    mock_db.complaint.find_many = AsyncMock(side_effect=find_many)
    mock_db.complaint.count = AsyncMock(side_effect=count)
    return seen


class TestListIsScopedToTheCaller:
    def test_a_patient_cannot_ask_for_everything(self, patient_client, stub_list):
        # No complainantId at all: before the fix this returned the whole table.
        res = patient_client.get("/api/v1/admin/complaints")
        assert res.status_code == 200
        assert stub_list["where"]["complainantId"] == MOCK_PATIENT.id

    def test_a_patient_cannot_ask_for_someone_else(self, patient_client, stub_list):
        res = patient_client.get(
            "/api/v1/admin/complaints?complainantId=somebody-else"
        )
        assert res.status_code == 200
        assert stub_list["where"]["complainantId"] == MOCK_PATIENT.id

    def test_a_therapist_is_scoped_too(self, therapist_client, stub_list):
        # The therapist side matters most: the complaints filed *against* them
        # name the patient who filed them.
        res = therapist_client.get(
            "/api/v1/admin/complaints?complainantId=patient-1"
        )
        assert res.status_code == 200
        assert stub_list["where"]["complainantId"] == MOCK_THERAPIST_USER.id

    def test_an_admin_still_sees_everything(self, admin_client, stub_list):
        res = admin_client.get("/api/v1/admin/complaints")
        assert res.status_code == 200
        assert "complainantId" not in stub_list["where"]

    def test_and_can_still_filter_by_complainant(self, admin_client, stub_list):
        res = admin_client.get("/api/v1/admin/complaints?complainantId=patient-1")
        assert res.status_code == 200
        assert stub_list["where"]["complainantId"] == "patient-1"

    def test_other_filters_survive_the_scoping(self, patient_client, stub_list):
        res = patient_client.get(
            "/api/v1/admin/complaints?type=therapist&status=Open"
        )
        assert res.status_code == 200
        assert stub_list["where"]["type"] == "therapist"
        assert stub_list["where"]["status"] == "Open"
        assert stub_list["where"]["complainantId"] == MOCK_PATIENT.id


BODY = {
    "type": "therapist",
    "complainantId": "somebody-else",
    "complainantName": "Somebody Else",
    "againstId": "therapist-1",
    "againstName": "Dr Someone",
    "category": "Safety concern",
    "description": "A safety concern serious enough to be worth forging.",
}


@pytest.fixture
def stub_create(mock_db):
    """Captures what was written."""
    seen = {}

    async def create(**kwargs):
        seen["data"] = kwargs.get("data")
        return _complaint(**{
            k: v for k, v in kwargs.get("data", {}).items()
            if k in ("complainantId", "complainantName")
        })

    mock_db.complaint.create = AsyncMock(side_effect=create)
    mock_db.adminnotification.create = AsyncMock(return_value=SimpleNamespace(id="n1"))
    return seen


class TestTheComplainantIsTheCaller:
    def test_a_patient_cannot_file_as_somebody_else(self, patient_client, stub_create):
        res = patient_client.post("/api/v1/admin/complaints", json=BODY)
        assert res.status_code == 201
        assert stub_create["data"]["complainantId"] == MOCK_PATIENT.id
        assert stub_create["data"]["complainantName"] == MOCK_PATIENT.name

    def test_a_therapist_cannot_either(self, therapist_client, stub_create):
        res = therapist_client.post("/api/v1/admin/complaints", json=BODY)
        assert res.status_code == 201
        assert stub_create["data"]["complainantId"] == MOCK_THERAPIST_USER.id

    def test_the_rest_of_the_complaint_is_still_the_caller_s_to_set(
        self, patient_client, stub_create
    ):
        res = patient_client.post("/api/v1/admin/complaints", json=BODY)
        assert res.status_code == 201
        assert stub_create["data"]["againstId"] == "therapist-1"
        assert stub_create["data"]["category"] == "Safety concern"

    def test_an_admin_may_still_record_one_on_someone_s_behalf(
        self, admin_client, stub_create
    ):
        # Support takes complaints by phone; those are not filed by the admin.
        res = admin_client.post("/api/v1/admin/complaints", json=BODY)
        assert res.status_code == 201
        assert stub_create["data"]["complainantId"] == "somebody-else"
        assert stub_create["data"]["complainantName"] == "Somebody Else"

    def test_the_admin_notification_names_the_real_complainant(
        self, patient_client, stub_create, mock_db
    ):
        res = patient_client.post("/api/v1/admin/complaints", json=BODY)
        assert res.status_code == 201
        message = mock_db.adminnotification.create.call_args.kwargs["data"]["message"]
        assert MOCK_PATIENT.name in message
        assert "Somebody Else" not in message, (
            "the queue must not repeat the forged name back to the admin "
            "reading it"
        )


class TestTheTypeIsWhoFiledIt:
    """`type` is the queue a complaint lands in (admin lists filter on exactly
    `patient` / `therapist`, meaning who filed it). The mobile app sent
    `Therapist` for a patient's complaint (who it is about, capitalised), so it
    matched neither admin tab and the complaint was never seen (SCRUM-126)."""

    def test_a_patient_s_complaint_lands_in_the_patient_queue(
        self, patient_client, stub_create
    ):
        res = patient_client.post(
            "/api/v1/admin/complaints", json={**BODY, "type": "Therapist"}
        )
        assert res.status_code == 201
        assert stub_create["data"]["type"] == "patient"

    def test_a_therapist_s_complaint_lands_in_the_therapist_queue(
        self, therapist_client, stub_create
    ):
        res = therapist_client.post(
            "/api/v1/admin/complaints", json={**BODY, "type": "Patient"}
        )
        assert res.status_code == 201
        assert stub_create["data"]["type"] == "therapist"

    def test_an_admin_still_chooses_the_type(self, admin_client, stub_create):
        res = admin_client.post(
            "/api/v1/admin/complaints", json={**BODY, "type": "billing_dispute"}
        )
        assert res.status_code == 201
        assert stub_create["data"]["type"] == "billing_dispute"
