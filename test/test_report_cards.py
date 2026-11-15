"""Progress report cards: a therapist's notes and card per completed visit.

``PUT/GET /reports/session/{id}``, the flags on the therapist's session list,
the new filters and fields on the report lists, and the rule that a patient
only sees (and can only download) what was shared with them.
"""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app import get_optional_user

from .conftest import (
    MOCK_ADMIN,
    MOCK_COMPLETED_SESSION,
    MOCK_PATIENT,
    MOCK_SESSION,
    MOCK_THERAPIST_PROFILE,
    MOCK_THERAPIST_USER,
    NOW,
    _test_app,
)

PDF = b"%PDF-1.4\n% a progress card\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
SESSION_URL = "/api/v1/reports/session/session-completed-1"


def _row(**over):
    base = dict(
        id="report-x",
        patientId="patient-1",
        therapistId="therapist-1",
        sessionId="session-completed-1",
        kind="NOTE",
        title="Session notes",
        content="",
        fileUrl=None,
        fileName=None,
        fileSize=None,
        sharedWithPatient=True,
        createdAt=NOW,
        updatedAt=NOW,
    )
    base.update(over)
    return SimpleNamespace(**base)


def _matches(row, where):
    for key, want in where.items():
        have = getattr(row, key, None)
        if isinstance(want, dict) and "in" in want:
            if have not in want["in"]:
                return False
        elif have != want:
            return False
    return True


class FakeReports:
    """The Report table, enough of it for the session-report endpoint."""

    def __init__(self, mock_db, rows=()):
        self.rows = list(rows)
        self._n = 0
        report = mock_db.report
        report.find_many.side_effect = self.find_many
        report.create.side_effect = self.create
        report.update.side_effect = self.update
        report.delete.side_effect = self.delete

    async def find_many(self, where=None, **_):
        return [r for r in self.rows if _matches(r, where or {})]

    async def create(self, data):
        self._n += 1
        row = _row(**{"id": f"new-{self._n}", "content": "", **data})
        self.rows.append(row)
        return row

    async def update(self, where, data):
        row = next(r for r in self.rows if r.id == where["id"])
        for key, value in data.items():
            setattr(row, key, value)
        return row

    async def delete(self, where):
        self.rows = [r for r in self.rows if r.id != where["id"]]


@pytest.fixture
def files(tmp_path):
    """Reports are written under a throwaway upload root."""
    with patch("app.routers.reports.REPORTS_ROOT", tmp_path):
        yield tmp_path


@pytest.fixture
def notify():
    with patch("app.routers.reports.notify_report_uploaded", new=AsyncMock()) as m:
        yield m


@pytest.fixture
def own_visit(mock_db):
    """The signed-in therapist's completed visit."""
    mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
    mock_db.session.find_unique.return_value = MOCK_COMPLETED_SESSION
    return mock_db


def _card(name="card.pdf", content=PDF):
    return {"card": (name, content, "application/octet-stream")}


class TestSaveSessionReport:
    def test_notes_only(self, therapist_client, own_visit, files, notify):
        table = FakeReports(own_visit)

        response = therapist_client.put(SESSION_URL, data={"notes": "  Knee better  "})

        assert response.status_code == 200
        assert response.json() == {
            "sessionId": "session-completed-1",
            "share": True,
            "notes": "Knee better",
            "card": None,
            "hasNotes": True,
            "hasProgressCard": False,
        }
        (note,) = table.rows
        assert (note.kind, note.title, note.content) == (
            "NOTE",
            "Session notes",
            "Knee better",
        )
        assert (note.patientId, note.therapistId, note.sharedWithPatient) == (
            "patient-1",
            "therapist-1",
            True,
        )
        # the visit's own notes follow
        own_visit.session.update.assert_awaited_once_with(
            where={"id": "session-completed-1"}, data={"notes": "Knee better"}
        )
        assert list(files.iterdir()) == []

    def test_card_only(self, therapist_client, own_visit, files, notify):
        table = FakeReports(own_visit)

        response = therapist_client.put(SESSION_URL, files=_card("Week 3.pdf"))

        assert response.status_code == 200
        body = response.json()
        assert body["hasNotes"] is False and body["hasProgressCard"] is True
        assert body["notes"] == ""
        assert body["card"]["fileName"] == "Week 3.pdf"
        assert body["card"]["fileSize"] == len(PDF)
        (card,) = table.rows
        assert (card.kind, card.title, card.content) == ("PROGRESS_CARD", "Progress card", "")
        assert card.fileUrl == body["card"]["url"]
        assert card.fileUrl.startswith("/api/v1/uploads/patient-1/")
        assert card.fileUrl.endswith(f"?name=Week%203.pdf&size={len(PDF)}")
        stored = list((files / "patient-1").iterdir())
        assert [p.read_bytes() for p in stored] == [PDF]
        assert stored[0].suffix == ".pdf"
        own_visit.session.update.assert_not_awaited()

    def test_notes_and_card(self, therapist_client, own_visit, files, notify):
        table = FakeReports(own_visit)

        response = therapist_client.put(
            SESSION_URL, data={"notes": "Good week"}, files=_card("c.png", PNG)
        )

        assert response.status_code == 200
        body = response.json()
        assert body["hasNotes"] and body["hasProgressCard"]
        assert sorted(r.kind for r in table.rows) == ["NOTE", "PROGRESS_CARD"]
        # one message to the patient, about the card
        notify.assert_awaited_once()
        assert notify.await_args.kwargs["title"] == "Progress card"
        assert notify.await_args.kwargs["patient_user_id"] == "patient-1"

    def test_the_patient_is_told_once_when_something_is_shared(
        self, therapist_client, own_visit, files, notify
    ):
        FakeReports(own_visit)

        therapist_client.put(SESSION_URL, data={"notes": "Good week"})

        notify.assert_awaited_once()
        args = notify.await_args
        assert args.args[0] is own_visit
        assert args.kwargs["title"] == "Session notes"
        assert args.kwargs["therapist_name"] == MOCK_THERAPIST_PROFILE.name

    def test_not_shared_is_not_announced_and_is_stored_private(
        self, therapist_client, own_visit, files, notify
    ):
        table = FakeReports(own_visit)

        response = therapist_client.put(
            SESSION_URL, data={"notes": "Private", "share": "false"}, files=_card()
        )

        assert response.status_code == 200
        assert response.json()["share"] is False
        assert [r.sharedWithPatient for r in table.rows] == [False, False]
        notify.assert_not_awaited()

    def test_replace_overwrites_and_removes_the_old_file(
        self, therapist_client, own_visit, files, notify
    ):
        old = files / "patient-1" / "old.pdf"
        old.parent.mkdir()
        old.write_bytes(PDF)
        table = FakeReports(
            own_visit,
            [
                _row(
                    id="card-1",
                    kind="PROGRESS_CARD",
                    title="Progress card",
                    fileUrl="/api/v1/uploads/patient-1/old.pdf?name=a.pdf&size=26",
                    fileName="a.pdf",
                    fileSize=26,
                )
            ],
        )

        response = therapist_client.put(SESSION_URL, files=_card("new.png", PNG))

        assert response.status_code == 200
        (card,) = table.rows  # still one card, same record
        assert card.id == "card-1"
        assert card.fileName == "new.png" and card.fileSize == len(PNG)
        assert not old.exists()
        assert [p.read_bytes() for p in (files / "patient-1").iterdir()] == [PNG]
        notify.assert_awaited_once()

    def test_changing_the_notes_updates_the_one_note(
        self, therapist_client, own_visit, files, notify
    ):
        table = FakeReports(own_visit, [_row(id="note-1", content="Old")])

        response = therapist_client.put(SESSION_URL, data={"notes": "New"})

        assert response.status_code == 200
        (note,) = table.rows
        assert note.id == "note-1" and note.content == "New"
        notify.assert_awaited_once()

    def test_only_switching_share_does_not_notify(
        self, therapist_client, own_visit, files, notify
    ):
        table = FakeReports(
            own_visit,
            [
                _row(id="note-1", content="Same", sharedWithPatient=False),
                _row(
                    id="card-1",
                    kind="PROGRESS_CARD",
                    content="",
                    fileUrl="/api/v1/uploads/patient-1/x.pdf",
                    fileName="x.pdf",
                    fileSize=1,
                    sharedWithPatient=False,
                ),
            ],
        )

        response = therapist_client.put(
            SESSION_URL, data={"notes": "Same", "share": "true"}
        )

        assert response.status_code == 200
        assert response.json()["share"] is True
        assert [r.sharedWithPatient for r in table.rows] == [True, True]
        notify.assert_not_awaited()
        own_visit.session.update.assert_not_awaited()

    def test_notes_left_out_keep_the_saved_notes(
        self, therapist_client, own_visit, files, notify
    ):
        table = FakeReports(own_visit, [_row(id="note-1", content="Keep me")])

        response = therapist_client.put(SESSION_URL, files=_card())

        assert response.json()["notes"] == "Keep me"
        assert {r.kind for r in table.rows} == {"NOTE", "PROGRESS_CARD"}

    def test_blank_notes_remove_them_and_clear_the_visit_notes(
        self, therapist_client, own_visit, files, notify
    ):
        own_visit.session.find_unique.return_value = SimpleNamespace(
            **{**vars(MOCK_COMPLETED_SESSION), "notes": "Old"}
        )
        table = FakeReports(
            own_visit,
            [
                _row(id="note-1", content="Old"),
                _row(id="card-1", kind="PROGRESS_CARD", fileUrl="/api/v1/uploads/patient-1/x.pdf"),
            ],
        )

        response = therapist_client.put(SESSION_URL, data={"notes": "   "})

        assert response.status_code == 200
        assert response.json()["hasNotes"] is False
        assert [r.id for r in table.rows] == ["card-1"]
        own_visit.session.update.assert_awaited_once_with(
            where={"id": "session-completed-1"}, data={"notes": None}
        )

    def test_an_empty_notes_field_removes_the_notes_too(
        self, therapist_client, own_visit, files, notify
    ):
        table = FakeReports(
            own_visit,
            [
                _row(id="note-1", content="Old"),
                _row(id="card-1", kind="PROGRESS_CARD", fileUrl="/api/v1/uploads/patient-1/x.pdf"),
            ],
        )

        response = therapist_client.put(SESSION_URL, data={"notes": "", "share": "true"})

        assert response.status_code == 200
        assert response.json()["hasNotes"] is False
        assert [r.id for r in table.rows] == ["card-1"]

    def test_nothing_to_save_is_400(self, therapist_client, own_visit, files, notify):
        FakeReports(own_visit)

        for data in ({}, {"notes": "   "}, {"share": "true"}):
            response = therapist_client.put(SESSION_URL, data=data)
            assert response.status_code == 400, data
        notify.assert_not_awaited()

    def test_emptying_the_last_record_is_400(
        self, therapist_client, own_visit, files, notify
    ):
        FakeReports(own_visit, [_row(id="note-1", content="Only")])

        response = therapist_client.put(SESSION_URL, data={"notes": ""})

        assert response.status_code == 400

    def test_another_therapists_visit_is_403(self, therapist_client, own_visit, files):
        own_visit.session.find_unique.return_value = SimpleNamespace(
            **{**vars(MOCK_COMPLETED_SESSION), "therapistId": "someone-else"}
        )

        response = therapist_client.put(SESSION_URL, data={"notes": "x"})

        assert response.status_code == 403
        own_visit.report.create.assert_not_awaited()

    def test_only_therapists_may_save(self, patient_client, admin_client, mock_db):
        assert patient_client.put(SESSION_URL, data={"notes": "x"}).status_code == 403
        mock_db.report.create.assert_not_awaited()

    def test_admin_is_403(self, admin_client, mock_db):
        assert admin_client.put(SESSION_URL, data={"notes": "x"}).status_code == 403

    def test_unknown_session_is_404(self, therapist_client, own_visit, files):
        own_visit.session.find_unique.return_value = None

        assert therapist_client.put(SESSION_URL, data={"notes": "x"}).status_code == 404

    @pytest.mark.parametrize("state", ["SCHEDULED", "IN_PROGRESS", "CANCELLED"])
    def test_the_visit_must_be_completed(self, therapist_client, own_visit, files, state):
        own_visit.session.find_unique.return_value = SimpleNamespace(
            **{**vars(MOCK_COMPLETED_SESSION), "status": state}
        )

        response = therapist_client.put(SESSION_URL, data={"notes": "x"})

        assert response.status_code == 409
        assert "completed" in response.json()["detail"]
        own_visit.report.create.assert_not_awaited()

    def test_notes_over_500_characters_are_refused(
        self, therapist_client, own_visit, files
    ):
        FakeReports(own_visit)

        ok = therapist_client.put(SESSION_URL, data={"notes": "a" * 500})
        too_long = therapist_client.put(SESSION_URL, data={"notes": "a" * 501})

        assert ok.status_code == 200
        assert too_long.status_code == 422

    @pytest.mark.parametrize("name", ["card.gif", "card.docx", "card.exe", "card"])
    def test_other_file_types_are_refused(self, therapist_client, own_visit, files, name):
        response = therapist_client.put(SESSION_URL, files=_card(name, PDF))

        assert response.status_code == 400
        assert not (files / "patient-1").exists()

    def test_a_file_that_is_not_what_it_says_is_refused(
        self, therapist_client, own_visit, files
    ):
        response = therapist_client.put(SESSION_URL, files=_card("fake.pdf", b"not a pdf"))

        assert response.status_code == 400
        own_visit.report.create.assert_not_awaited()

    def test_a_file_over_10_mb_is_refused(self, therapist_client, own_visit, files):
        big = PDF + b"0" * (10 * 1024 * 1024)

        response = therapist_client.put(SESSION_URL, files=_card("big.pdf", big))

        assert response.status_code == 413
        own_visit.report.create.assert_not_awaited()

    def test_a_refused_replacement_keeps_the_old_card(
        self, therapist_client, own_visit, files
    ):
        old = files / "patient-1" / "old.pdf"
        old.parent.mkdir()
        old.write_bytes(PDF)
        FakeReports(
            own_visit,
            [
                _row(
                    id="card-1",
                    kind="PROGRESS_CARD",
                    fileUrl="/api/v1/uploads/patient-1/old.pdf",
                )
            ],
        )

        response = therapist_client.put(SESSION_URL, files=_card("bad.gif", PNG))

        assert response.status_code == 400
        assert old.exists()


class TestGetSessionReport:
    def test_nothing_saved_is_empty(self, therapist_client, own_visit):
        FakeReports(own_visit)

        response = therapist_client.get(SESSION_URL)

        assert response.status_code == 200
        assert response.json() == {
            "sessionId": "session-completed-1",
            "share": True,
            "notes": "",
            "card": None,
            "hasNotes": False,
            "hasProgressCard": False,
        }

    def test_shape_when_saved(self, therapist_client, own_visit):
        FakeReports(
            own_visit,
            [
                _row(id="n", content="Good", sharedWithPatient=False),
                _row(
                    id="c",
                    kind="PROGRESS_CARD",
                    fileUrl="/api/v1/uploads/patient-1/a.pdf?name=a.pdf&size=9",
                    fileName="a.pdf",
                    fileSize=9,
                    sharedWithPatient=False,
                ),
            ],
        )

        response = therapist_client.get(SESSION_URL)

        assert response.json() == {
            "sessionId": "session-completed-1",
            "share": False,
            "notes": "Good",
            "card": {
                "url": "/api/v1/uploads/patient-1/a.pdf?name=a.pdf&size=9",
                "fileName": "a.pdf",
                "fileSize": 9,
            },
            "hasNotes": True,
            "hasProgressCard": True,
        }

    def test_works_before_the_visit_is_completed(self, therapist_client, own_visit):
        own_visit.session.find_unique.return_value = MOCK_SESSION
        own_visit.session.find_unique.return_value = SimpleNamespace(
            **{**vars(MOCK_SESSION), "therapistId": "therapist-1"}
        )
        FakeReports(own_visit)

        assert therapist_client.get(SESSION_URL).status_code == 200

    def test_another_therapists_visit_is_403(self, therapist_client, own_visit):
        own_visit.session.find_unique.return_value = SimpleNamespace(
            **{**vars(MOCK_COMPLETED_SESSION), "therapistId": "someone-else"}
        )

        assert therapist_client.get(SESSION_URL).status_code == 403

    def test_patient_is_403(self, patient_client):
        assert patient_client.get(SESSION_URL).status_code == 403

    def test_unknown_session_is_404(self, therapist_client, own_visit):
        own_visit.session.find_unique.return_value = None

        assert therapist_client.get(SESSION_URL).status_code == 404


class TestSessionListFlags:
    def _list(self, client, mock_db, rows):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        done = SimpleNamespace(**{**vars(MOCK_COMPLETED_SESSION), "id": "s-done"})
        plain = SimpleNamespace(**{**vars(MOCK_COMPLETED_SESSION), "id": "s-plain"})
        both = SimpleNamespace(**{**vars(MOCK_COMPLETED_SESSION), "id": "s-both"})
        mock_db.session.find_many.return_value = [done, plain, both]
        mock_db.session.count.return_value = 3
        mock_db.report.find_many.return_value = rows
        response = client.get("/api/v1/sessions")
        assert response.status_code == 200
        return {s["id"]: s for s in response.json()["sessions"]}

    def test_flags_come_from_one_query(self, therapist_client, mock_db):
        rows = [
            _row(sessionId="s-done", kind="NOTE"),
            _row(sessionId="s-both", kind="NOTE"),
            _row(sessionId="s-both", kind="PROGRESS_CARD"),
        ]

        sessions = self._list(therapist_client, mock_db, rows)

        assert (sessions["s-done"]["hasNotes"], sessions["s-done"]["hasProgressCard"]) == (True, False)
        assert (sessions["s-plain"]["hasNotes"], sessions["s-plain"]["hasProgressCard"]) == (False, False)
        assert (sessions["s-both"]["hasNotes"], sessions["s-both"]["hasProgressCard"]) == (True, True)
        mock_db.report.find_many.assert_awaited_once()
        where = mock_db.report.find_many.await_args.kwargs["where"]
        assert where["sessionId"] == {"in": ["s-done", "s-plain", "s-both"]}

    def test_patient_list_is_false_and_runs_no_query(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = [MOCK_SESSION]
        mock_db.session.count.return_value = 1

        rows = patient_client.get("/api/v1/sessions").json()["sessions"]

        assert (rows[0]["hasNotes"], rows[0]["hasProgressCard"]) == (False, False)
        mock_db.report.find_many.assert_not_awaited()

    def test_a_single_session_is_false(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.find_unique.return_value = MOCK_SESSION

        body = therapist_client.get("/api/v1/sessions/session-1").json()

        assert (body["hasNotes"], body["hasProgressCard"]) == (False, False)


class TestTherapistReportList:
    def _row(self, **over):
        return _row(patient=SimpleNamespace(name="Asha Rai"), **over)

    def test_new_fields_and_old_fields(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.report.find_many.return_value = [
            self._row(
                id="c",
                kind="PROGRESS_CARD",
                fileUrl="/api/v1/uploads/patient-1/a.pdf?name=a.pdf&size=9",
                fileName="a.pdf",
                fileSize=9,
                sharedWithPatient=False,
            )
        ]
        mock_db.report.count.return_value = 1

        body = therapist_client.get("/api/v1/reports/therapist").json()

        row = body["reports"][0]
        assert body["total"] == 1
        assert (row["kind"], row["sharedWithPatient"], row["fileName"], row["fileSize"]) == (
            "PROGRESS_CARD",
            False,
            "a.pdf",
            9,
        )
        assert row["patient"] == "Asha Rai"
        assert row["patientId"] == "patient-1"
        assert row["sessionId"] == "session-completed-1"
        assert row["files"] == ["/api/v1/uploads/patient-1/a.pdf?name=a.pdf&size=9"]
        assert {"id", "title", "content", "fileUrl", "date", "createdAt", "updatedAt"} <= set(row)

    def test_unfiltered_asks_only_for_the_therapists_reports(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE

        therapist_client.get("/api/v1/reports/therapist")

        assert mock_db.report.find_many.await_args.kwargs["where"] == {
            "therapistId": "therapist-1"
        }

    def test_filters_by_patient_and_kind(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE

        response = therapist_client.get(
            "/api/v1/reports/therapist?patientId=patient-9&kind=NOTE"
        )

        assert response.status_code == 200
        expected = {"therapistId": "therapist-1", "patientId": "patient-9", "kind": "NOTE"}
        assert mock_db.report.find_many.await_args.kwargs["where"] == expected
        assert mock_db.report.count.await_args.kwargs["where"] == expected

    @pytest.mark.parametrize("kind", ["PROGRESS_CARD", "NOTE", "FILE"])
    def test_each_kind_is_accepted(self, therapist_client, mock_db, kind):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE

        assert therapist_client.get(f"/api/v1/reports/therapist?kind={kind}").status_code == 200

    def test_an_unknown_kind_is_422(self, therapist_client):
        assert therapist_client.get("/api/v1/reports/therapist?kind=OTHER").status_code == 422


class TestMyPatientsReportCount:
    def test_report_count_per_patient(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = SimpleNamespace(id="therapist-1")
        visit = datetime(2024, 6, 15, 10, 30, 0)
        mock_db.session.find_many.return_value = [
            SimpleNamespace(patientId="p-1", date=visit, notes="", status="COMPLETED"),
            SimpleNamespace(patientId="p-1", date=visit, notes="", status="COMPLETED"),
            SimpleNamespace(patientId="p-2", date=visit, notes="", status="COMPLETED"),
        ]
        mock_db.user.count.return_value = 2
        mock_db.user.find_many.return_value = [
            SimpleNamespace(id=i, name=n, phone="", condition="", patientProfile=None)
            for i, n in (("p-1", "Asha"), ("p-2", "Binod"))
        ]
        mock_db.report.find_many.return_value = [
            _row(patientId="p-1", kind="NOTE"),
            _row(patientId="p-1", kind="PROGRESS_CARD"),
            _row(patientId="p-1", kind="FILE"),
        ]

        body = therapist_client.get("/api/v1/patients/my-patients").json()

        rows = {p["id"]: p for p in body["patients"]}
        assert rows["p-1"]["reportCount"] == 3
        assert rows["p-2"]["reportCount"] == 0
        # what was already there
        assert rows["p-1"]["sessions"] == 2
        assert rows["p-1"]["last"].startswith("2024-06-15")
        where = mock_db.report.find_many.await_args.kwargs["where"]
        assert where == {"therapistId": "therapist-1", "patientId": {"in": ["p-1", "p-2"]}}


class TestPatientReportList:
    def _shared(self, **over):
        return _row(
            id="r-1",
            kind="PROGRESS_CARD",
            title="Progress card",
            fileUrl="/api/v1/uploads/patient-1/a.pdf",
            fileName="a.pdf",
            fileSize=9,
            therapist=SimpleNamespace(name="Dr. Therapist", licenseNumber="NMC-1234"),
            **over,
        )

    def test_a_patient_asks_only_for_shared_reports(self, patient_client, mock_db):
        mock_db.report.find_many.return_value = []

        patient_client.get("/api/v1/reports")

        assert mock_db.report.find_many.await_args.kwargs["where"] == {
            "patientId": "patient-1",
            "sharedWithPatient": True,
        }
        assert mock_db.report.count.await_args.kwargs["where"] == {
            "patientId": "patient-1",
            "sharedWithPatient": True,
        }

    def test_row_carries_kind_file_and_therapist(self, patient_client, mock_db):
        mock_db.report.find_many.return_value = [self._shared()]

        (row,) = patient_client.get("/api/v1/reports").json()

        assert row["kind"] == "PROGRESS_CARD"
        assert (row["fileName"], row["fileSize"]) == ("a.pdf", 9)
        assert row["sessionId"] == "session-completed-1"
        assert row["createdAt"].startswith("2024-06-15")
        assert row["therapist"] == {"name": "Dr. Therapist", "nmcNumber": "NMC-1234"}
        # existing fields are unchanged
        assert {"id", "patientId", "therapistId", "title", "content", "fileUrl", "updatedAt"} <= set(row)

    @pytest.mark.parametrize("license_number", [None, "", "   "])
    def test_no_license_number_is_null(self, patient_client, mock_db, license_number):
        mock_db.report.find_many.return_value = [
            _row(therapist=SimpleNamespace(name="Dr. T", licenseNumber=license_number))
        ]

        (row,) = patient_client.get("/api/v1/reports").json()

        assert row["therapist"] == {"name": "Dr. T", "nmcNumber": None}

    def test_a_report_without_a_therapist_is_null(self, patient_client, mock_db):
        mock_db.report.find_many.return_value = [_row(therapist=None, therapistId=None)]

        (row,) = patient_client.get("/api/v1/reports").json()

        assert row["therapist"] is None

    def test_therapist_and_admin_see_every_row(self, therapist_client, admin_client, mock_db):
        mock_db.report.find_many.return_value = []

        for client in (therapist_client, admin_client):
            assert client.get("/api/v1/reports?patient_id=patient-1").status_code == 200
            assert mock_db.report.find_many.await_args.kwargs["where"] == {
                "patientId": "patient-1"
            }

    def test_a_private_report_is_not_found_by_id_for_the_patient(
        self, patient_client, mock_db
    ):
        mock_db.report.find_unique.return_value = _row(sharedWithPatient=False)

        assert patient_client.get("/api/v1/reports/report-x").status_code == 404

    def test_a_shared_report_is_found_by_id(self, patient_client, mock_db):
        mock_db.report.find_unique.return_value = _row(sharedWithPatient=True)

        assert patient_client.get("/api/v1/reports/report-x").status_code == 200


class TestReportFileAccess:
    """`/uploads/{patient_id}/{filename}` and the share switch."""

    @pytest.fixture
    def stored(self, tmp_path):
        folder = tmp_path / "patient-1"
        folder.mkdir()
        (folder / "card.pdf").write_bytes(PDF)
        with patch("app.routers.uploads.REPORTS_ROOT", tmp_path):
            yield tmp_path

    def _as(self, client, user):
        _test_app.dependency_overrides[get_optional_user] = lambda: user
        try:
            return client.get("/api/v1/uploads/patient-1/card.pdf")
        finally:
            _test_app.dependency_overrides.pop(get_optional_user, None)

    def test_the_patient_gets_a_shared_file(self, client, mock_db, stored):
        mock_db.report.find_first.return_value = _row(sharedWithPatient=True)

        response = self._as(client, MOCK_PATIENT)

        assert response.status_code == 200
        assert response.content == PDF
        where = mock_db.report.find_first.await_args.kwargs["where"]
        assert where["patientId"] == "patient-1"
        assert where["sharedWithPatient"] is True
        assert where["fileUrl"] == {"contains": "/api/v1/uploads/patient-1/card.pdf"}

    def test_the_patient_does_not_get_a_private_file(self, client, mock_db, stored):
        mock_db.report.find_first.return_value = None  # only a private row matches

        response = self._as(client, MOCK_PATIENT)

        assert response.status_code == 404

    def test_a_file_no_report_points_at_is_not_the_patients(self, client, mock_db, stored):
        mock_db.report.find_first.return_value = None

        assert self._as(client, MOCK_PATIENT).status_code == 404

    def test_the_filing_therapist_keeps_access(self, client, mock_db, stored):
        mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
        mock_db.session.count.return_value = 1
        mock_db.report.find_first.return_value = None

        response = self._as(client, MOCK_THERAPIST_USER)

        assert response.status_code == 200
        mock_db.report.find_first.assert_not_awaited()

    def test_an_admin_keeps_access(self, client, mock_db, stored):
        mock_db.report.find_first.return_value = None

        assert self._as(client, MOCK_ADMIN).status_code == 200

    def test_another_patient_is_still_403(self, client, mock_db, stored):
        other = SimpleNamespace(**{**vars(MOCK_PATIENT), "id": "patient-2"})

        assert self._as(client, other).status_code == 403
