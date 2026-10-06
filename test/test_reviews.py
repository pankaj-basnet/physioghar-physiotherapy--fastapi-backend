from types import SimpleNamespace

import pytest

from app.services.review import recompute_therapist_rating

from .conftest import MOCK_COMPLETED_SESSION, MOCK_REVIEW


class TestTherapistsToRate:
    def test_list_success(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = [MOCK_COMPLETED_SESSION]

        response = patient_client.get("/api/v1/reviews/therapists-to-rate")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["therapistName"] == "Dr. Therapist"
        assert data[0]["sessionId"] == "session-completed-1"

    def test_empty_list(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = []

        response = patient_client.get("/api/v1/reviews/therapists-to-rate")

        assert response.status_code == 200
        assert response.json() == []


class TestCreateReview:
    def test_create_success(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.review.find_first.return_value = None
        mock_db.session.find_unique.return_value = MOCK_COMPLETED_SESSION
        mock_db.review.create.return_value = MOCK_REVIEW

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 5, "comment": "Great therapist"},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["rating"] == 5
        assert data["comment"] == "Great therapist"

    def test_create_recomputes_the_therapists_rating(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.review.find_first.return_value = None
        mock_db.session.find_unique.return_value = MOCK_COMPLETED_SESSION
        mock_db.review.create.return_value = MOCK_REVIEW
        # What the table holds once this review is in: 5, 4 and 4.
        mock_db.review.find_many.return_value = [
            SimpleNamespace(rating=5),
            SimpleNamespace(rating=4),
            SimpleNamespace(rating=4),
        ]

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 5},
        )

        assert response.status_code == 201
        mock_db.review.find_many.assert_awaited_once_with(
            where={"therapistId": "therapist-1"}
        )
        mock_db.therapist.update.assert_awaited_once_with(
            where={"id": "therapist-1"},
            data={"rating": 4.3, "reviews": 3},
        )

    def test_refused_review_leaves_the_rating_alone(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.review.find_first.return_value = MOCK_REVIEW
        mock_db.session.find_unique.return_value = MOCK_COMPLETED_SESSION

        patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 1},
        )

        mock_db.therapist.update.assert_not_awaited()

    @pytest.mark.parametrize(
        "status_value", ["SCHEDULED", "IN_PROGRESS", "CANCELLED", "PENDING_HOLD"]
    )
    def test_only_a_completed_session_can_be_reviewed(
        self, patient_client, mock_db, status_value
    ):
        mock_db.review.find_unique.return_value = None
        mock_db.review.find_first.return_value = None
        mock_db.session.find_unique.return_value = SimpleNamespace(
            **{**vars(MOCK_COMPLETED_SESSION), "status": status_value}
        )

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 5},
        )

        assert response.status_code == 400
        assert "completed" in response.text
        mock_db.review.create.assert_not_awaited()
        mock_db.therapist.update.assert_not_awaited()

    def test_someone_elses_session_is_still_a_404(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.review.find_first.return_value = None
        mock_db.session.find_unique.return_value = SimpleNamespace(
            **{**vars(MOCK_COMPLETED_SESSION), "patientId": "someone-else"}
        )

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 5},
        )

        assert response.status_code == 404

    def test_duplicate_therapist_review(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.review.find_first.return_value = MOCK_REVIEW
        mock_db.session.find_unique.return_value = MOCK_COMPLETED_SESSION

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 4, "comment": "Good"},
        )

        assert response.status_code == 409
        assert "already reviewed this therapist" in response.text

    def test_missing_session(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.review.find_first.return_value = None
        mock_db.session.find_unique.return_value = None

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "nonexistent", "rating": 5, "comment": "Great"},
        )

        assert response.status_code == 404

    def test_invalid_rating(self, patient_client, mock_db):
        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 6, "comment": "Great"},
        )

        # Rejected by the request model (le=5) before the handler runs.
        assert response.status_code == 422


class TestListReviews:
    def test_list_success(self, patient_client, mock_db):
        mock_db.review.find_many.return_value = [MOCK_REVIEW]
        mock_db.review.count.return_value = 1

        response = patient_client.get("/api/v1/reviews")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 1
        assert len(data["reviews"]) == 1
        assert data["reviews"][0]["rating"] == 5

    def test_empty_list(self, patient_client, mock_db):
        mock_db.review.find_many.return_value = []
        mock_db.review.count.return_value = 0

        response = patient_client.get("/api/v1/reviews")

        assert response.status_code == 200
        data = response.json()
        assert data["total"] == 0
        assert data["reviews"] == []


class TestRecomputeTherapistRating:
    async def test_average_is_rounded_to_one_decimal(self, mock_db):
        mock_db.review.find_many.return_value = [
            SimpleNamespace(rating=r) for r in (5, 5, 4)
        ]

        await recompute_therapist_rating(mock_db, "t1")

        mock_db.therapist.update.assert_awaited_once_with(
            where={"id": "t1"}, data={"rating": 4.7, "reviews": 3}
        )

    async def test_no_reviews_is_zero_not_a_division_error(self, mock_db):
        mock_db.review.find_many.return_value = []

        await recompute_therapist_rating(mock_db, "t1")

        mock_db.therapist.update.assert_awaited_once_with(
            where={"id": "t1"}, data={"rating": 0.0, "reviews": 0}
        )
