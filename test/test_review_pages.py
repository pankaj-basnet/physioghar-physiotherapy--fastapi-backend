"""`GET /therapists/{id}/reviews`: the public ratings and reviews of one therapist."""

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from .conftest import MOCK_THERAPIST_PROFILE

URL = "/api/v1/therapists/therapist-1/reviews"
APPROVED_OWNER = SimpleNamespace(id="therapist-user-1", status="APPROVED")


def review(rid, rating, *, name="Sita Karki", show_name=False, tags=(), comment="Good", days=0):
    return SimpleNamespace(
        id=rid,
        patientId=f"patient-{rid}",
        therapistId="therapist-1",
        rating=rating,
        comment=comment,
        tags=list(tags),
        showName=show_name,
        createdAt=datetime(2026, 11, 8, tzinfo=UTC) - timedelta(days=days),
        patient=SimpleNamespace(name=name),
        session=SimpleNamespace(status="COMPLETED"),
    )


@pytest.fixture
def seeded(client, mock_db):
    """Everything the page reads, with the page and the whole set told apart.

    The route reads the whole set once for the summary (no `include`) and one
    page with the reviewers loaded (`include`).
    """
    state = SimpleNamespace(page=[], everything=[])

    async def find_many(**kwargs):
        return state.page if "include" in kwargs else state.everything

    mock_db.therapist.find_unique.return_value = MOCK_THERAPIST_PROFILE
    mock_db.user.find_unique.return_value = APPROVED_OWNER
    mock_db.review.find_many.side_effect = find_many
    state.db = mock_db
    state.client = client
    return state


def cursor_for(sort, rid):
    raw = json.dumps({"sort": sort, "id": rid}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


class TestVisibility:
    def test_anyone_can_read_an_approved_therapists_reviews(self, seeded):
        assert seeded.client.get(URL).status_code == 200

    def test_an_unknown_therapist_is_a_404(self, seeded):
        seeded.db.therapist.find_unique.return_value = None

        assert seeded.client.get(URL).status_code == 404

    def test_an_unapproved_therapist_is_hidden_from_the_public(self, seeded):
        seeded.db.user.find_unique.return_value = SimpleNamespace(
            id="therapist-user-1", status="PENDING"
        )

        assert seeded.client.get(URL).status_code == 404


class TestSummary:
    def test_average_count_distribution_and_top_tags(self, seeded):
        seeded.everything = [
            review("a", 5, tags=["ON_TIME", "PROFESSIONAL"]),
            review("b", 5, tags=["ON_TIME"]),
            review("c", 4),
            review("d", 1, tags=["HELPED_MY_PAIN"]),
        ]

        summary = seeded.client.get(URL).json()["summary"]

        assert summary["average"] == 3.8
        assert summary["count"] == 4
        assert summary["distribution"] == {"5": 2, "4": 1, "3": 0, "2": 0, "1": 1}
        assert summary["topTags"] == [
            {"tag": "ON_TIME", "count": 2},
            {"tag": "HELPED_MY_PAIN", "count": 1},
            {"tag": "PROFESSIONAL", "count": 1},
        ]

    def test_no_reviews_is_a_zero_summary_and_an_empty_page(self, seeded):
        body = seeded.client.get(URL).json()

        assert body == {
            "summary": {
                "average": 0.0,
                "count": 0,
                "distribution": {"5": 0, "4": 0, "3": 0, "2": 0, "1": 0},
                "topTags": [],
            },
            "items": [],
            "nextCursor": None,
        }

    def test_the_summary_covers_every_review_not_only_the_page(self, seeded):
        seeded.everything = [review(str(i), 5) for i in range(30)]
        seeded.page = seeded.everything[:2]

        body = seeded.client.get(URL + "?limit=2").json()

        assert body["summary"]["count"] == 30
        assert len(body["items"]) == 2

    def test_only_this_therapists_reviews_are_counted(self, seeded):
        seeded.client.get(URL)

        wheres = [c.kwargs["where"] for c in seeded.db.review.find_many.await_args_list]
        assert wheres == [{"therapistId": "therapist-1"}] * 2


class TestItems:
    def test_an_anonymous_review_reads_verified_patient(self, seeded):
        seeded.page = [review("a", 5, show_name=False)]

        item = seeded.client.get(URL).json()["items"][0]

        assert item["displayName"] == "Verified patient"
        assert item["verifiedVisit"] is True

    def test_a_shown_name_is_the_first_name_and_the_last_initial(self, seeded):
        seeded.page = [review("a", 5, show_name=True, name="Sita Karki")]

        item = seeded.client.get(URL).json()["items"][0]

        assert item["displayName"] == "Sita K."

    def test_the_item_has_the_contract_fields_and_nothing_personal(self, seeded):
        seeded.page = [review("a", 4, show_name=True, tags=["ON_TIME"], comment="Fine")]

        item = seeded.client.get(URL).json()["items"][0]

        assert set(item) == {
            "id", "rating", "comment", "tags", "displayName", "verifiedVisit", "createdAt",
        }
        assert item["rating"] == 4
        assert item["comment"] == "Fine"
        assert item["tags"] == ["ON_TIME"]
        assert "Karki" not in str(item)
        assert "patient" not in str(item).lower().replace("verified patient", "")

    def test_reviewers_come_with_the_page_in_one_query(self, seeded):
        seeded.page = [review("a", 5), review("b", 4)]

        seeded.client.get(URL)

        assert seeded.db.review.find_many.await_count == 2
        page_call = next(
            c for c in seeded.db.review.find_many.await_args_list if "include" in c.kwargs
        )
        assert page_call.kwargs["include"] == {"patient": True}
        seeded.db.user.find_unique.assert_awaited_once()


class TestSortAndPaging:
    @pytest.mark.parametrize(
        "sort, order",
        [
            (None, [{"createdAt": "desc"}, {"id": "desc"}]),
            ("newest", [{"createdAt": "desc"}, {"id": "desc"}]),
            ("highest", [{"rating": "desc"}, {"createdAt": "desc"}, {"id": "desc"}]),
            ("lowest", [{"rating": "asc"}, {"createdAt": "desc"}, {"id": "desc"}]),
        ],
    )
    def test_the_order_is_stable_with_ties_on_created_at_then_id(self, seeded, sort, order):
        seeded.client.get(URL + (f"?sort={sort}" if sort else ""))

        page_call = next(
            c for c in seeded.db.review.find_many.await_args_list if "include" in c.kwargs
        )
        assert page_call.kwargs["order"] == order

    def test_an_unknown_sort_is_a_422(self, seeded):
        assert seeded.client.get(URL + "?sort=random").status_code == 422

    @pytest.mark.parametrize("limit", [0, 51, -1])
    def test_limit_is_between_1_and_50(self, seeded, limit):
        assert seeded.client.get(URL + f"?limit={limit}").status_code == 422

    def test_the_default_page_is_ten_and_one_extra_row_tells_whether_more_follow(self, seeded):
        seeded.client.get(URL)

        page_call = next(
            c for c in seeded.db.review.find_many.await_args_list if "include" in c.kwargs
        )
        assert page_call.kwargs["take"] == 11
        assert "cursor" not in page_call.kwargs

    def test_a_full_page_with_more_behind_it_gives_a_cursor(self, seeded):
        seeded.page = [review("a", 5), review("b", 4), review("c", 3)]

        body = seeded.client.get(URL + "?limit=2").json()

        assert [i["id"] for i in body["items"]] == ["a", "b"]
        assert body["nextCursor"] == cursor_for("newest", "b")

    def test_the_last_page_has_no_cursor(self, seeded):
        seeded.page = [review("a", 5), review("b", 4)]

        body = seeded.client.get(URL + "?limit=2").json()

        assert len(body["items"]) == 2
        assert body["nextCursor"] is None

    def test_the_cursor_resumes_after_its_row(self, seeded):
        seeded.client.get(URL + "?sort=highest&cursor=" + cursor_for("highest", "b"))

        page_call = next(
            c for c in seeded.db.review.find_many.await_args_list if "include" in c.kwargs
        )
        assert page_call.kwargs["cursor"] == {"id": "b"}
        assert page_call.kwargs["skip"] == 1

    def test_a_cursor_from_another_sort_is_a_400(self, seeded):
        response = seeded.client.get(URL + "?sort=lowest&cursor=" + cursor_for("newest", "b"))

        assert response.status_code == 400
        assert "cursor" in response.text.lower()

    def test_garbage_in_the_cursor_is_a_400(self, seeded):
        assert seeded.client.get(URL + "?cursor=%25%25").status_code == 400
