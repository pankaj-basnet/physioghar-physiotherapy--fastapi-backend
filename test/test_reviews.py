from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from prisma.errors import UniqueViolationError

from app.services.review import recompute_therapist_rating

from .conftest import MOCK_COMPLETED_SESSION, MOCK_REVIEW


def completed_session(**overrides):
    return SimpleNamespace(**{**vars(MOCK_COMPLETED_SESSION), **overrides})


def review_row(**overrides):
    return SimpleNamespace(
        **{
            **vars(MOCK_REVIEW),
            "createdAt": datetime.now(UTC) - timedelta(hours=1),
            **overrides,
        }
    )


def ago(**kwargs):
    return datetime.now(UTC) - timedelta(**kwargs)


class TestToRate:
    @pytest.mark.parametrize("path", ["to-rate", "therapists-to-rate"])
    def test_list_success(self, patient_client, mock_db, path):
        mock_db.session.find_many.return_value = [MOCK_COMPLETED_SESSION]

        response = patient_client.get(f"/api/v1/reviews/{path}")

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 1
        assert data[0]["therapistName"] == "Dr. Therapist"
        assert data[0]["sessionId"] == "session-completed-1"
        assert data[0]["therapistId"] == "therapist-1"
        assert data[0]["sessionType"] == "HOME_VISIT"
        assert data[0]["rateUntil"] == (
            MOCK_COMPLETED_SESSION.endedAt + timedelta(days=14)
        ).isoformat().replace("+00:00", "Z")

    def test_carries_the_therapists_photo(self, patient_client, mock_db):
        therapist = SimpleNamespace(
            **{**vars(MOCK_COMPLETED_SESSION.therapist), "mediaUrls": "/uploads/doc.pdf,/uploads/photo-abc.jpg"}
        )
        mock_db.session.find_many.return_value = [completed_session(therapist=therapist)]

        data = patient_client.get("/api/v1/reviews/to-rate").json()

        assert data[0]["therapistPhoto"] == "/uploads/photo-abc.jpg"

    def test_no_photo_is_null(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = [MOCK_COMPLETED_SESSION]

        data = patient_client.get("/api/v1/reviews/to-rate").json()

        assert data[0]["therapistPhoto"] is None

    def test_empty_list(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = []

        response = patient_client.get("/api/v1/reviews/to-rate")

        assert response.status_code == 200
        assert response.json() == []

    def test_one_row_per_session_even_for_the_same_therapist(
        self, patient_client, mock_db
    ):
        mock_db.session.find_many.return_value = [
            completed_session(id="s1", endedAt=ago(days=1)),
            completed_session(id="s2", endedAt=ago(days=2)),
        ]

        data = patient_client.get("/api/v1/reviews/to-rate").json()

        assert [row["sessionId"] for row in data] == ["s1", "s2"]

    def test_newest_first(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = [
            completed_session(id="old", endedAt=ago(days=5)),
            completed_session(id="new", endedAt=ago(days=1)),
            completed_session(id="mid", endedAt=ago(days=3)),
        ]

        data = patient_client.get("/api/v1/reviews/to-rate").json()

        assert [row["sessionId"] for row in data] == ["new", "mid", "old"]

    def test_a_visit_with_no_end_time_sorts_by_its_date(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = [
            completed_session(id="dated", endedAt=None, date=ago(days=2)),
            completed_session(id="ended", endedAt=ago(days=1)),
        ]

        data = patient_client.get("/api/v1/reviews/to-rate").json()

        assert [row["sessionId"] for row in data] == ["ended", "dated"]

    def test_a_closed_window_is_left_out(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = [
            completed_session(id="closed", endedAt=ago(days=15)),
            completed_session(id="open", endedAt=ago(days=13)),
        ]

        data = patient_client.get("/api/v1/reviews/to-rate").json()

        assert [row["sessionId"] for row in data] == ["open"]

    def test_limit(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = [
            completed_session(id=f"s{i}", endedAt=ago(days=i + 1)) for i in range(5)
        ]

        data = patient_client.get("/api/v1/reviews/to-rate?limit=2").json()

        assert [row["sessionId"] for row in data] == ["s0", "s1"]

    def test_asks_the_database_only_for_this_patients_unreviewed_completed_visits(
        self, patient_client, mock_db
    ):
        mock_db.session.find_many.return_value = []

        patient_client.get("/api/v1/reviews/to-rate")

        kwargs = mock_db.session.find_many.await_args.kwargs
        where = kwargs["where"]
        assert where["patientId"] == "patient-1"
        assert where["status"] == "COMPLETED"
        assert where["review"] is None
        assert "OR" in where
        assert kwargs["include"] == {"therapist": True}
        mock_db.review.find_many.assert_not_awaited()

    def test_a_therapist_gets_a_403(self, therapist_client, mock_db):
        assert therapist_client.get("/api/v1/reviews/to-rate").status_code == 403


class TestCreateReview:
    def test_create_success(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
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

    def test_the_response_carries_the_contract_fields(self, patient_client, mock_db):
        created = review_row(tags=["ON_TIME"], showName=True)
        mock_db.review.find_unique.return_value = None
        mock_db.session.find_unique.return_value = MOCK_COMPLETED_SESSION
        mock_db.review.create.return_value = created

        data = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 5, "tags": ["ON_TIME"], "showName": True},
        ).json()

        assert data["id"] == "review-1"
        assert data["sessionId"] == "session-completed-1"
        assert data["therapistId"] == "therapist-1"
        assert data["therapistName"] == MOCK_COMPLETED_SESSION.therapist.name
        assert data["tags"] == ["ON_TIME"]
        assert data["showName"] is True
        assert data["editedAt"] is None
        assert data["editableUntil"] == (created.createdAt + timedelta(hours=48)).isoformat().replace("+00:00", "Z")
        assert data["canEdit"] is True

    def test_tags_and_name_switch_are_stored(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.session.find_unique.return_value = MOCK_COMPLETED_SESSION
        mock_db.review.create.return_value = review_row()

        patient_client.post(
            "/api/v1/reviews",
            json={
                "sessionId": "session-completed-1",
                "rating": 4,
                "tags": ["ON_TIME", "PROFESSIONAL"],
                "showName": True,
            },
        )

        data = mock_db.review.create.await_args.kwargs["data"]
        assert data["tags"] == ["ON_TIME", "PROFESSIONAL"]
        assert data["showName"] is True
        assert data["patientId"] == "patient-1"
        assert data["therapistId"] == "therapist-1"

    def test_defaults_are_no_tags_and_anonymous(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.session.find_unique.return_value = MOCK_COMPLETED_SESSION
        mock_db.review.create.return_value = review_row()

        patient_client.post(
            "/api/v1/reviews", json={"sessionId": "session-completed-1", "rating": 4}
        )

        data = mock_db.review.create.await_args.kwargs["data"]
        assert data["tags"] == []
        assert data["showName"] is False

    def test_create_recomputes_the_therapists_rating(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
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

    def test_a_second_visit_with_the_same_therapist_can_be_rated(
        self, patient_client, mock_db
    ):
        # One review per session, not per therapist: the first visit's review
        # does not block the second.
        mock_db.review.find_unique.return_value = None
        mock_db.review.find_first.return_value = MOCK_REVIEW
        mock_db.session.find_unique.return_value = completed_session(id="session-2")
        mock_db.review.create.return_value = review_row(sessionId="session-2")

        response = patient_client.post(
            "/api/v1/reviews", json={"sessionId": "session-2", "rating": 4}
        )

        assert response.status_code == 201

    def test_an_already_reviewed_session_is_a_409(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = MOCK_REVIEW
        mock_db.session.find_unique.return_value = MOCK_COMPLETED_SESSION

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 1},
        )

        assert response.status_code == 409
        assert "This session has already been reviewed" in response.text
        mock_db.review.create.assert_not_awaited()
        mock_db.therapist.update.assert_not_awaited()

    def test_losing_the_race_on_the_unique_key_is_a_409(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.session.find_unique.return_value = MOCK_COMPLETED_SESSION
        mock_db.review.create.side_effect = UniqueViolationError(
            {"user_facing_error": {"meta": {"target": ["sessionId"]}}}
        )

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 1},
        )

        assert response.status_code == 409
        assert "This session has already been reviewed" in response.text
        mock_db.therapist.update.assert_not_awaited()

    @pytest.mark.parametrize(
        "status_value", ["SCHEDULED", "IN_PROGRESS", "CANCELLED", "PENDING_HOLD"]
    )
    def test_only_a_completed_session_can_be_reviewed(
        self, patient_client, mock_db, status_value
    ):
        mock_db.review.find_unique.return_value = None
        mock_db.session.find_unique.return_value = completed_session(status=status_value)

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 5},
        )

        assert response.status_code == 400
        assert "completed" in response.text
        mock_db.review.create.assert_not_awaited()
        mock_db.therapist.update.assert_not_awaited()

    def test_a_closed_rating_window_is_a_400(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.session.find_unique.return_value = completed_session(endedAt=ago(days=15))

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 5},
        )

        assert response.status_code == 400
        assert "The rating window for this session has closed" in response.text
        mock_db.review.create.assert_not_awaited()

    def test_the_window_falls_back_to_the_session_date(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.session.find_unique.return_value = completed_session(
            endedAt=None, date=ago(days=13)
        )
        mock_db.review.create.return_value = review_row()

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 5},
        )

        assert response.status_code == 201

    def test_someone_elses_session_is_a_404(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.session.find_unique.return_value = completed_session(patientId="someone-else")

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 5},
        )

        assert response.status_code == 404
        mock_db.review.create.assert_not_awaited()

    def test_someone_elses_reviewed_session_is_still_a_404(self, patient_client, mock_db):
        # The 409 must not confirm that a stranger's session was reviewed.
        mock_db.review.find_unique.return_value = MOCK_REVIEW
        mock_db.session.find_unique.return_value = completed_session(patientId="someone-else")

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "session-completed-1", "rating": 5},
        )

        assert response.status_code == 404

    def test_missing_session(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None
        mock_db.session.find_unique.return_value = None

        response = patient_client.post(
            "/api/v1/reviews",
            json={"sessionId": "nonexistent", "rating": 5, "comment": "Great"},
        )

        assert response.status_code == 404

    def test_a_therapist_cannot_review(self, therapist_client, mock_db):
        response = therapist_client.post(
            "/api/v1/reviews", json={"sessionId": "session-completed-1", "rating": 5}
        )

        assert response.status_code == 403

    @pytest.mark.parametrize(
        "body",
        [
            {"sessionId": "s1", "rating": 6},
            {"sessionId": "s1", "rating": 0},
            {"sessionId": "s1", "rating": 5, "comment": "x" * 2001},
            {"sessionId": "s1", "rating": 5, "tags": ["RUDE"]},
            {"sessionId": "s1", "rating": 5, "tags": ["ON_TIME", "ON_TIME"]},
            {"sessionId": "s1", "rating": 5, "tags": "ON_TIME"},
            {"rating": 5},
        ],
    )
    def test_an_invalid_body_is_a_422(self, patient_client, mock_db, body):
        response = patient_client.post("/api/v1/reviews", json=body)

        assert response.status_code == 422
        mock_db.session.find_unique.assert_not_awaited()


class TestLegacyCreateBody:
    """Released apps post `{therapistId, rating, comment}` with no session."""

    def test_resolves_the_most_recent_ratable_visit_with_that_therapist(
        self, patient_client, mock_db
    ):
        newest = completed_session(id="session-new", endedAt=ago(days=1))
        older = completed_session(id="session-old", endedAt=ago(days=3))
        mock_db.session.find_many.return_value = [newest, older]
        mock_db.session.find_unique.return_value = newest
        mock_db.review.find_unique.return_value = None
        mock_db.review.create.return_value = review_row(sessionId="session-new")

        response = patient_client.post(
            "/api/v1/reviews",
            json={"therapistId": "therapist-1", "rating": 4, "comment": "Good"},
        )

        assert response.status_code == 201
        where = mock_db.session.find_many.await_args.kwargs["where"]
        assert where["patientId"] == "patient-1"
        assert where["therapistId"] == "therapist-1"
        assert where["status"] == "COMPLETED"
        assert where["review"] is None
        assert mock_db.review.create.await_args.kwargs["data"]["sessionId"] == "session-new"

    def test_skips_a_visit_whose_window_has_closed(self, patient_client, mock_db):
        closed = completed_session(id="session-closed", endedAt=ago(days=20))
        open_ = completed_session(id="session-open", endedAt=ago(days=10))
        mock_db.session.find_many.return_value = [closed, open_]
        mock_db.session.find_unique.return_value = open_
        mock_db.review.find_unique.return_value = None
        mock_db.review.create.return_value = review_row(sessionId="session-open")

        response = patient_client.post(
            "/api/v1/reviews", json={"therapistId": "therapist-1", "rating": 5}
        )

        assert response.status_code == 201
        assert mock_db.review.create.await_args.kwargs["data"]["sessionId"] == "session-open"

    def test_no_ratable_visit_is_a_clear_400(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = [
            completed_session(endedAt=ago(days=20))
        ]

        response = patient_client.post(
            "/api/v1/reviews", json={"therapistId": "therapist-1", "rating": 5}
        )

        assert response.status_code == 400
        assert "no completed session" in response.text.lower()
        mock_db.review.create.assert_not_awaited()

    def test_no_visit_at_all_is_a_clear_400(self, patient_client, mock_db):
        mock_db.session.find_many.return_value = []

        response = patient_client.post(
            "/api/v1/reviews", json={"therapistId": "therapist-1", "rating": 5}
        )

        assert response.status_code == 400
        mock_db.review.create.assert_not_awaited()


class TestEditReview:
    def test_edits_every_field_and_stamps_editedat(self, patient_client, mock_db):
        existing = review_row()
        mock_db.review.find_unique.return_value = existing
        mock_db.review.update.return_value = review_row(
            rating=3, comment="Fine", tags=["PROFESSIONAL"], showName=True, editedAt=ago(seconds=1)
        )

        response = patient_client.put(
            "/api/v1/reviews/review-1",
            json={"rating": 3, "comment": "Fine", "tags": ["PROFESSIONAL"], "showName": True},
        )

        assert response.status_code == 200
        kwargs = mock_db.review.update.await_args.kwargs
        assert kwargs["where"] == {"id": "review-1"}
        data = kwargs["data"]
        assert {k: data[k] for k in ("rating", "comment", "tags", "showName")} == {
            "rating": 3,
            "comment": "Fine",
            "tags": ["PROFESSIONAL"],
            "showName": True,
        }
        assert abs((data["editedAt"] - datetime.now(UTC)).total_seconds()) < 5
        body = response.json()
        assert body["rating"] == 3
        assert body["editedAt"] is not None

    def test_only_the_fields_sent_change(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = review_row()
        mock_db.review.update.return_value = review_row(rating=2)

        patient_client.put("/api/v1/reviews/review-1", json={"rating": 2})

        data = mock_db.review.update.await_args.kwargs["data"]
        assert set(data) == {"rating", "editedAt"}

    def test_a_comment_can_be_cleared_with_null(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = review_row()
        mock_db.review.update.return_value = review_row(comment=None)

        patient_client.put("/api/v1/reviews/review-1", json={"comment": None})

        data = mock_db.review.update.await_args.kwargs["data"]
        assert data["comment"] is None

    def test_edit_recomputes_the_aggregates(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = review_row()
        mock_db.review.update.return_value = review_row(rating=1)
        mock_db.review.find_many.return_value = [
            SimpleNamespace(rating=1),
            SimpleNamespace(rating=4),
        ]

        patient_client.put("/api/v1/reviews/review-1", json={"rating": 1})

        mock_db.therapist.update.assert_awaited_once_with(
            where={"id": "therapist-1"}, data={"rating": 2.5, "reviews": 2}
        )

    def test_still_editable_just_inside_48_hours(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = review_row(createdAt=ago(hours=47, minutes=59))
        mock_db.review.update.return_value = review_row()

        response = patient_client.put("/api/v1/reviews/review-1", json={"rating": 2})

        assert response.status_code == 200

    def test_closed_after_48_hours(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = review_row(createdAt=ago(hours=48, minutes=1))

        response = patient_client.put("/api/v1/reviews/review-1", json={"rating": 2})

        assert response.status_code == 400
        assert "The edit window for this review has closed" in response.text
        mock_db.review.update.assert_not_awaited()
        mock_db.therapist.update.assert_not_awaited()

    def test_an_earlier_edit_does_not_extend_the_window(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = review_row(
            createdAt=ago(hours=49), editedAt=ago(hours=1)
        )

        response = patient_client.put("/api/v1/reviews/review-1", json={"rating": 2})

        assert response.status_code == 400

    def test_someone_elses_review_is_a_404(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = review_row(patientId="someone-else")

        response = patient_client.put("/api/v1/reviews/review-1", json={"rating": 2})

        assert response.status_code == 404
        mock_db.review.update.assert_not_awaited()

    def test_unknown_review_is_a_404(self, patient_client, mock_db):
        mock_db.review.find_unique.return_value = None

        response = patient_client.put("/api/v1/reviews/nope", json={"rating": 2})

        assert response.status_code == 404

    def test_a_therapist_cannot_edit(self, therapist_client, mock_db):
        response = therapist_client.put("/api/v1/reviews/review-1", json={"rating": 2})

        assert response.status_code == 403

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"rating": 9},
            {"rating": None},
            {"tags": ["RUDE"]},
            {"tags": ["ON_TIME", "ON_TIME"]},
            {"tags": None},
            {"showName": None},
            {"comment": "x" * 2001},
        ],
    )
    def test_an_invalid_body_is_a_422(self, patient_client, mock_db, body):
        response = patient_client.put("/api/v1/reviews/review-1", json=body)

        assert response.status_code == 422
        mock_db.review.update.assert_not_awaited()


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

    def test_rows_carry_the_new_fields(self, patient_client, mock_db):
        mock_db.review.find_many.return_value = [
            review_row(tags=["ON_TIME"], showName=True, editedAt=ago(minutes=5))
        ]
        mock_db.review.count.return_value = 1

        row = patient_client.get("/api/v1/reviews").json()["reviews"][0]

        assert row["tags"] == ["ON_TIME"]
        assert row["showName"] is True
        assert row["editedAt"] is not None
        assert row["canEdit"] is True
        assert row["therapistName"] == "Dr. Therapist"
        assert mock_db.review.find_many.await_args.kwargs["include"] == {"therapist": True}

    def test_a_review_past_48_hours_cannot_be_edited(self, patient_client, mock_db):
        mock_db.review.find_many.return_value = [review_row(createdAt=ago(hours=49))]
        mock_db.review.count.return_value = 1

        row = patient_client.get("/api/v1/reviews").json()["reviews"][0]

        assert row["canEdit"] is False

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
