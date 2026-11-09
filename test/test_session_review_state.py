"""`reviewState`, `rateUntil` and `myReview` on a patient's session objects."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from .conftest import MOCK_COMPLETED_SESSION, MOCK_SESSION


def ago(**kwargs):
    return datetime.now(UTC) - timedelta(**kwargs)


def completed(sid, **overrides):
    return SimpleNamespace(
        **{**vars(MOCK_COMPLETED_SESSION), "id": sid, "endedAt": ago(days=1), **overrides}
    )


def review_for(sid, **overrides):
    return SimpleNamespace(
        **{
            "id": f"review-{sid}",
            "sessionId": sid,
            "rating": 4,
            "createdAt": ago(hours=1),
            **overrides,
        }
    )


def listed(patient_client, mock_db, sessions, reviews=()):
    mock_db.session.find_many.return_value = sessions
    mock_db.session.count.return_value = len(sessions)
    mock_db.review.find_many.return_value = list(reviews)
    body = patient_client.get("/api/v1/sessions").json()
    return {s["id"]: s for s in body["sessions"]}


class TestPatientList:
    def test_an_unrated_recent_visit_is_ratable(self, patient_client, mock_db):
        s = completed("c1", endedAt=ago(days=1))

        row = listed(patient_client, mock_db, [s])["c1"]

        assert row["reviewState"] == "RATABLE"
        assert row["rateUntil"] == (s.endedAt + timedelta(days=14)).isoformat().replace(
            "+00:00", "Z"
        )
        assert row["myReview"] is None

    def test_a_rated_visit_carries_its_review(self, patient_client, mock_db):
        s = completed("c1")
        r = review_for("c1")

        row = listed(patient_client, mock_db, [s], [r])["c1"]

        assert row["reviewState"] == "RATED"
        assert row["myReview"] == {
            "id": "review-c1",
            "rating": 4,
            "editableUntil": (r.createdAt + timedelta(hours=48)).isoformat().replace(
                "+00:00", "Z"
            ),
            "canEdit": True,
        }

    def test_a_rated_visit_past_the_edit_window_cannot_be_edited(self, patient_client, mock_db):
        row = listed(
            patient_client,
            mock_db,
            [completed("c1", endedAt=ago(days=10))],
            [review_for("c1", createdAt=ago(hours=49))],
        )["c1"]

        assert row["reviewState"] == "RATED"
        assert row["myReview"]["canEdit"] is False

    def test_a_visit_past_the_window_is_closed(self, patient_client, mock_db):
        row = listed(patient_client, mock_db, [completed("c1", endedAt=ago(days=15))])["c1"]

        assert row["reviewState"] == "CLOSED"
        assert row["myReview"] is None

    def test_anything_not_completed_is_none_with_no_deadline(self, patient_client, mock_db):
        row = listed(patient_client, mock_db, [MOCK_SESSION])["session-1"]

        assert row["reviewState"] == "NONE"
        assert row["rateUntil"] is None
        assert row["myReview"] is None

    def test_the_reviews_of_a_whole_page_are_one_query(self, patient_client, mock_db):
        sessions = [completed(f"c{i}") for i in range(5)] + [MOCK_SESSION]

        listed(patient_client, mock_db, sessions)

        assert mock_db.review.find_many.await_count == 1
        where = mock_db.review.find_many.await_args.kwargs["where"]
        assert where == {"sessionId": {"in": ["c0", "c1", "c2", "c3", "c4"]}}

    def test_no_completed_visit_means_no_review_query(self, patient_client, mock_db):
        listed(patient_client, mock_db, [MOCK_SESSION])

        mock_db.review.find_many.assert_not_awaited()

    def test_existing_fields_are_untouched(self, patient_client, mock_db):
        row = listed(patient_client, mock_db, [completed("c1")])["c1"]

        assert row["therapistName"] == "Dr. Therapist"
        assert row["status"] == "COMPLETED"
        assert row["fee"] == 1500.0


class TestPatientDetail:
    def test_the_detail_has_the_same_fields(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = completed("c1")
        mock_db.review.find_many.return_value = [review_for("c1")]

        body = patient_client.get("/api/v1/sessions/c1").json()

        assert body["reviewState"] == "RATED"
        assert body["myReview"]["id"] == "review-c1"

    def test_a_ratable_detail(self, patient_client, mock_db):
        mock_db.session.find_unique.return_value = completed("c1")
        mock_db.review.find_many.return_value = []

        body = patient_client.get("/api/v1/sessions/c1").json()

        assert body["reviewState"] == "RATABLE"
        assert body["rateUntil"] is not None


class TestPatientUpdate:
    URL = "/api/v1/sessions/c1"

    def put(self, client, mock_db, session, reviews=()):
        mock_db.session.find_unique.return_value = session
        mock_db.session.update.return_value = session
        mock_db.review.find_many.return_value = list(reviews)
        return client.put(self.URL, json={"notes": "thanks"})

    def test_an_unrated_completed_visit_stays_ratable(self, patient_client, mock_db):
        response = self.put(patient_client, mock_db, completed("c1"))

        assert response.status_code == 200, response.text
        assert response.json()["reviewState"] == "RATABLE"
        assert response.json()["rateUntil"] is not None

    def test_a_rated_visit_keeps_its_review(self, patient_client, mock_db):
        response = self.put(patient_client, mock_db, completed("c1"), [review_for("c1")])

        body = response.json()
        assert body["reviewState"] == "RATED"
        assert body["myReview"]["id"] == "review-c1"

    def test_a_visit_that_is_not_completed_is_none(self, patient_client, mock_db):
        response = self.put(patient_client, mock_db, completed("c1", status="SCHEDULED"))

        assert response.json()["reviewState"] == "NONE"
        mock_db.review.find_many.assert_not_awaited()

    def test_a_therapists_update_is_not_given_a_review_state(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_COMPLETED_SESSION.therapist
        response = self.put(therapist_client, mock_db, completed("c1"))

        assert response.json()["reviewState"] == "NONE"
        mock_db.review.find_many.assert_not_awaited()


class TestOtherViewers:
    def test_a_therapists_list_is_not_given_a_review_state(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = MOCK_COMPLETED_SESSION.therapist
        mock_db.session.find_many.return_value = [completed("c1")]
        mock_db.session.count.return_value = 1

        row = therapist_client.get("/api/v1/sessions").json()["sessions"][0]

        assert row["reviewState"] == "NONE"
        assert row["myReview"] is None
        mock_db.review.find_many.assert_not_awaited()
