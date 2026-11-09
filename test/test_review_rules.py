from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services.review_rules import (
    REVIEW_TAGS,
    VERIFIED_PATIENT,
    average_rating,
    can_edit,
    decode_cursor,
    display_name,
    editable_until,
    encode_cursor,
    rate_until,
    review_state,
    summarize_reviews,
    validate_tags,
)

ENDED = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def session(status="COMPLETED", ended_at=ENDED, date=datetime(2026, 10, 30, tzinfo=UTC)):
    return SimpleNamespace(status=status, endedAt=ended_at, date=date)


def review(created_at=ENDED):
    return SimpleNamespace(createdAt=created_at)


class TestValidateTags:
    def test_the_five_contract_keys(self):
        assert REVIEW_TAGS == (
            "ON_TIME",
            "FRIENDLY_RESPECTFUL",
            "HELPED_MY_PAIN",
            "CLEAR_EXPLANATION",
            "PROFESSIONAL",
        )

    def test_any_subset_passes_and_keeps_its_order(self):
        assert validate_tags(["PROFESSIONAL", "ON_TIME"]) == ["PROFESSIONAL", "ON_TIME"]

    def test_none_and_empty_are_no_tags(self):
        assert validate_tags(None) == []
        assert validate_tags([]) == []

    def test_an_unknown_key_is_refused(self):
        with pytest.raises(ValueError, match="Unknown review tag"):
            validate_tags(["ON_TIME", "RUDE"])

    def test_keys_are_case_sensitive(self):
        with pytest.raises(ValueError):
            validate_tags(["on_time"])

    def test_a_duplicate_is_refused(self):
        with pytest.raises(ValueError, match="Duplicate review tag"):
            validate_tags(["ON_TIME", "ON_TIME"])


class TestRateUntil:
    def test_is_the_end_of_the_visit_plus_the_window(self):
        assert rate_until(session()) == ENDED + 14 * DAY

    def test_falls_back_to_the_session_date_without_an_end_time(self):
        s = session(ended_at=None, date=datetime(2026, 10, 30, tzinfo=UTC))
        assert rate_until(s) == datetime(2026, 11, 13, tzinfo=UTC)

    def test_a_naive_stored_value_is_read_as_utc(self):
        s = session(ended_at=datetime(2026, 11, 1, 9, 0))
        assert rate_until(s) == ENDED + 14 * DAY

    def test_follows_the_configured_window(self, monkeypatch):
        monkeypatch.setattr(settings, "review_rating_window_days", 3)
        assert rate_until(session()) == ENDED + 3 * DAY


class TestEditableUntil:
    def test_is_creation_plus_48_hours(self):
        assert editable_until(review()) == ENDED + timedelta(hours=48)

    def test_follows_the_configured_window(self, monkeypatch):
        monkeypatch.setattr(settings, "review_edit_window_hours", 1)
        assert editable_until(review()) == ENDED + timedelta(hours=1)

    def test_can_edit_up_to_and_including_the_deadline(self):
        deadline = ENDED + timedelta(hours=48)
        assert can_edit(review(), deadline) is True
        assert can_edit(review(), deadline - timedelta(seconds=1)) is True

    def test_cannot_edit_one_second_after_the_deadline(self):
        deadline = ENDED + timedelta(hours=48)
        assert can_edit(review(), deadline + timedelta(seconds=1)) is False


class TestDisplayName:
    def test_hidden_name_is_verified_patient(self):
        assert display_name("Sita Karki", False) == VERIFIED_PATIENT == "Verified patient"

    def test_first_name_and_last_initial(self):
        assert display_name("Sita Karki", True) == "Sita K."

    def test_the_initial_is_taken_from_the_last_word_and_uppercased(self):
        assert display_name("sita bahadur karki", True) == "sita K."

    def test_a_one_word_name_is_just_that_word(self):
        assert display_name("Sita", True) == "Sita"

    def test_a_blank_name_stays_anonymous_even_when_shown(self):
        assert display_name("   ", True) == VERIFIED_PATIENT
        assert display_name(None, True) == VERIFIED_PATIENT


class TestReviewState:
    def test_anything_not_completed_is_none(self):
        for status in ("SCHEDULED", "IN_PROGRESS", "CANCELLED", "PENDING_HOLD"):
            assert review_state(session(status=status), None, ENDED) == "NONE"

    def test_a_review_makes_it_rated_even_after_the_window(self):
        late = ENDED + 100 * DAY
        assert review_state(session(), review(), late) == "RATED"

    def test_ratable_inside_the_window(self):
        assert review_state(session(), None, ENDED + 5 * DAY) == "RATABLE"

    def test_ratable_exactly_at_the_deadline(self):
        assert review_state(session(), None, ENDED + 14 * DAY) == "RATABLE"

    def test_closed_one_second_after_the_deadline(self):
        now = ENDED + 14 * DAY + timedelta(seconds=1)
        assert review_state(session(), None, now) == "CLOSED"

    def test_without_an_end_time_the_session_date_starts_the_window(self):
        s = session(ended_at=None, date=datetime(2026, 10, 30, tzinfo=UTC))
        assert review_state(s, None, datetime(2026, 11, 13, tzinfo=UTC)) == "RATABLE"
        assert review_state(s, None, datetime(2026, 11, 13, 0, 0, 1, tzinfo=UTC)) == "CLOSED"

    def test_a_naive_now_is_read_as_utc(self):
        assert review_state(session(), None, datetime(2026, 11, 2)) == "RATABLE"


def rv(rating, tags=()):
    return SimpleNamespace(rating=rating, tags=list(tags))


class TestAverageRating:
    def test_one_decimal(self):
        assert average_rating([5, 5, 4]) == 4.7

    def test_rounds_half_up_not_to_even(self):
        # 17 / 4 = 4.25, which float rounding alone would give as 4.2.
        assert average_rating([5, 4, 4, 4]) == 4.3

    def test_nothing_is_zero(self):
        assert average_rating([]) == 0.0


class TestSummarizeReviews:
    def test_an_empty_summary_still_has_all_five_distribution_keys(self):
        assert summarize_reviews([]) == {
            "average": 0.0,
            "count": 0,
            "distribution": {"5": 0, "4": 0, "3": 0, "2": 0, "1": 0},
            "topTags": [],
        }

    def test_counts_average_and_distribution(self):
        summary = summarize_reviews([rv(5), rv(5), rv(4), rv(1)])

        assert summary["count"] == 4
        assert summary["average"] == 3.8
        assert summary["distribution"] == {"5": 2, "4": 1, "3": 0, "2": 0, "1": 1}

    def test_top_tags_are_the_four_most_counted(self):
        rows = (
            [rv(5, ["ON_TIME"])] * 5
            + [rv(5, ["PROFESSIONAL", "ON_TIME"])] * 4
            + [rv(4, ["HELPED_MY_PAIN"])] * 3
            + [rv(4, ["CLEAR_EXPLANATION"])] * 2
            + [rv(4, ["FRIENDLY_RESPECTFUL"])]
        )

        assert summarize_reviews(rows)["topTags"] == [
            {"tag": "ON_TIME", "count": 9},
            {"tag": "PROFESSIONAL", "count": 4},
            {"tag": "HELPED_MY_PAIN", "count": 3},
            {"tag": "CLEAR_EXPLANATION", "count": 2},
        ]

    def test_equal_counts_follow_the_order_of_the_tag_list(self):
        rows = [rv(5, ["PROFESSIONAL"]), rv(5, ["ON_TIME"])]

        assert [t["tag"] for t in summarize_reviews(rows)["topTags"]] == [
            "ON_TIME",
            "PROFESSIONAL",
        ]

    def test_reviews_without_tags_add_none(self):
        assert summarize_reviews([rv(5), rv(4)])["topTags"] == []


class TestCursor:
    def test_round_trips(self):
        assert decode_cursor(encode_cursor("highest", "abc"), "highest") == "abc"

    def test_is_opaque(self):
        assert "abc" not in encode_cursor("newest", "abc")

    def test_a_cursor_from_another_sort_is_refused(self):
        with pytest.raises(ValueError):
            decode_cursor(encode_cursor("newest", "abc"), "lowest")

    @pytest.mark.parametrize("junk", ["", "not-base64!!", "e30", "bnVsbA"])
    def test_garbage_is_refused(self, junk):
        with pytest.raises(ValueError):
            decode_cursor(junk, "newest")
