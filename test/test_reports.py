from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from .conftest import MOCK_REPORT, MOCK_PATIENT, MOCK_THERAPIST_PROFILE

REPORT_CREATE_DATA = {
    "patientId": "patient-1",
    "title": "New Report",
    "content": "Report content",
}
WITH_SESSION = {**REPORT_CREATE_DATA, "sessionId": "session-1"}


def _visit(**overrides):
    fields = {
        "id": "session-1",
        "therapistId": MOCK_THERAPIST_PROFILE.id,
        "patientId": "patient-1",
        "status": "COMPLETED",
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


class TestCreateReport:
    @pytest.fixture(autouse=True)
    def _no_files_on_disk(self):
        with patch("app.routers.reports._save_files", new=AsyncMock(return_value=[])):
            yield

    def test_create_by_therapist(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_unique.return_value = _visit()
        mock_db.report.create.return_value = MOCK_REPORT

        response = therapist_client.post("/api/v1/reports", data=WITH_SESSION)

        assert response.status_code == 201
        assert response.json()["id"] == "report-1"
        assert mock_db.report.create.await_args.kwargs["data"]["sessionId"] == "session-1"

    def test_a_therapist_must_name_the_visit(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE

        with patch("app.routers.reports._save_files", new=AsyncMock()) as save:
            response = therapist_client.post("/api/v1/reports", data=REPORT_CREATE_DATA)

        assert response.status_code == 400
        assert "session is required" in response.json()["detail"]
        save.assert_not_awaited()
        mock_db.report.create.assert_not_awaited()

    @pytest.mark.parametrize("status", ["SCHEDULED", "IN_PROGRESS", "CANCELLED"])
    def test_a_therapist_cannot_report_before_the_visit_is_completed(
        self, therapist_client, mock_db, status
    ):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_unique.return_value = _visit(status=status)

        with patch("app.routers.reports._save_files", new=AsyncMock()) as save:
            response = therapist_client.post("/api/v1/reports", data=WITH_SESSION)

        assert response.status_code == 409
        assert "completed" in response.json()["detail"]
        save.assert_not_awaited()
        mock_db.report.create.assert_not_awaited()

    def test_another_therapists_visit_is_403_and_reveals_nothing(
        self, therapist_client, mock_db
    ):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        # Wrong patient and not completed: ownership must still be what answers.
        mock_db.session.find_unique.return_value = _visit(
            therapistId="therapist-2", patientId="someone-else", status="SCHEDULED"
        )

        response = therapist_client.post("/api/v1/reports", data=WITH_SESSION)

        assert response.status_code == 403
        assert response.json()["detail"] == "This visit belongs to another therapist"
        mock_db.report.create.assert_not_awaited()

    def test_the_patient_must_belong_to_the_visit(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_unique.return_value = _visit(patientId="someone-else")

        response = therapist_client.post("/api/v1/reports", data=WITH_SESSION)

        assert response.status_code == 400
        mock_db.report.create.assert_not_awaited()

    def test_an_unknown_visit_is_404(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_unique.return_value = None

        response = therapist_client.post("/api/v1/reports", data=WITH_SESSION)

        assert response.status_code == 404

    def test_create_by_admin(self, admin_client, mock_db):
        """Admins may still file a general report with no visit."""
        mock_db.therapist.find_unique.return_value = None
        mock_db.report.create.return_value = MOCK_REPORT

        response = admin_client.post("/api/v1/reports", data=REPORT_CREATE_DATA)

        assert response.status_code == 201
        mock_db.session.find_unique.assert_not_awaited()

    def test_admin_may_attach_any_status_visit_of_that_patient(
        self, admin_client, mock_db
    ):
        mock_db.therapist.find_unique.return_value = None
        mock_db.session.find_unique.return_value = _visit(status="SCHEDULED")
        mock_db.report.create.return_value = MOCK_REPORT

        response = admin_client.post("/api/v1/reports", data=WITH_SESSION)

        assert response.status_code == 201

    def test_admin_attaching_a_visit_of_another_patient_is_400(
        self, admin_client, mock_db
    ):
        mock_db.therapist.find_unique.return_value = None
        mock_db.session.find_unique.return_value = _visit(patientId="someone-else")

        response = admin_client.post("/api/v1/reports", data=WITH_SESSION)

        assert response.status_code == 400
        mock_db.report.create.assert_not_awaited()

    def test_a_json_body_is_refused(self, admin_client):
        response = admin_client.post("/api/v1/reports", json=REPORT_CREATE_DATA)

        assert response.status_code == 400

    def test_create_by_patient_forbidden(self, patient_client):
        response = patient_client.post("/api/v1/reports", data=REPORT_CREATE_DATA)

        assert response.status_code == 403


class TestListReports:
    def test_list_as_patient(self, patient_client, mock_db):
        mock_db.report.find_many.return_value = [MOCK_REPORT]

        response = patient_client.get("/api/v1/reports")

        assert response.status_code == 200
        assert len(response.json()) == 1
        assert response.json()[0]["id"] == "report-1"

    def test_list_as_therapist_with_patient_id(self, therapist_client, mock_db):
        mock_db.report.find_many.return_value = [MOCK_REPORT]

        response = therapist_client.get("/api/v1/reports?patient_id=patient-1")

        assert response.status_code == 200
        assert len(response.json()) == 1

    def test_list_as_therapist_without_patient_id(self, therapist_client):
        response = therapist_client.get("/api/v1/reports")

        assert response.status_code == 400

    def test_list_as_admin(self, admin_client, mock_db):
        mock_db.report.find_many.return_value = [MOCK_REPORT]

        response = admin_client.get("/api/v1/reports?patient_id=patient-1")

        assert response.status_code == 200
        assert len(response.json()) == 1


class TestGetReport:
    def test_get_by_id(self, patient_client, mock_db):
        mock_db.report.find_unique.return_value = MOCK_REPORT

        response = patient_client.get("/api/v1/reports/report-1")

        assert response.status_code == 200
        assert response.json()["id"] == "report-1"

    def test_get_not_found(self, patient_client, mock_db):
        mock_db.report.find_unique.return_value = None

        response = patient_client.get("/api/v1/reports/unknown")

        assert response.status_code == 404


class TestUpdateReport:
    def test_update_by_therapist(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.report.find_unique.return_value = MOCK_REPORT
        mock_db.report.update.return_value = MOCK_REPORT

        response = therapist_client.put(
            "/api/v1/reports/report-1", json={"title": "Updated"}
        )

        assert response.status_code == 200

    def test_update_by_admin(self, admin_client, mock_db):
        mock_db.report.find_unique.return_value = MOCK_REPORT
        mock_db.report.update.return_value = MOCK_REPORT

        response = admin_client.put(
            "/api/v1/reports/report-1", json={"title": "Updated"}
        )

        assert response.status_code == 200

    def test_update_by_patient_forbidden(self, patient_client):
        response = patient_client.put(
            "/api/v1/reports/report-1", json={"title": "Updated"}
        )

        assert response.status_code == 403

    def test_update_not_found(self, therapist_client, mock_db):
        mock_db.report.find_unique.return_value = None

        response = therapist_client.put(
            "/api/v1/reports/unknown", json={"title": "Updated"}
        )

        assert response.status_code == 404


class TestDeleteReport:
    def test_delete_by_therapist(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.report.find_unique.return_value = MOCK_REPORT

        response = therapist_client.delete("/api/v1/reports/report-1")

        assert response.status_code == 204

    def test_delete_by_admin(self, admin_client, mock_db):
        mock_db.report.find_unique.return_value = MOCK_REPORT

        response = admin_client.delete("/api/v1/reports/report-1")

        assert response.status_code == 204

    def test_delete_by_patient_forbidden(self, patient_client):
        response = patient_client.delete("/api/v1/reports/report-1")

        assert response.status_code == 403

    def test_delete_not_found(self, therapist_client, mock_db):
        mock_db.report.find_unique.return_value = None

        response = therapist_client.delete("/api/v1/reports/unknown")

        assert response.status_code == 404
