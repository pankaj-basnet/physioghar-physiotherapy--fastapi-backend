"""SCRUM-151: the bundled Kathmandu Valley gazetteer and place search."""

import json

import pytest

from app.services.places import (
    DEFAULT_SUGGESTIONS,
    PLACES_FILE,
    all_places,
    distance_to,
    places_within,
    search_places,
)
from app.services.service_area_check import point_regions

PLACES = {p.name: p for p in all_places()}


def km(a: str, b: str) -> float:
    return distance_to(PLACES[a], PLACES[b].latitude, PLACES[b].longitude)


class TestGazetteerData:
    def test_it_has_about_a_hundred_places(self):
        assert 90 <= len(all_places()) <= 150

    def test_every_row_has_exactly_the_four_fields(self):
        for row in json.loads(PLACES_FILE.read_text(encoding="utf-8")):
            assert set(row) == {"name", "city", "lat", "lng"}
            assert row["name"].strip() and row["city"].strip()

    def test_names_are_unique_per_city(self):
        keys = [(p.name.casefold(), p.city.casefold()) for p in all_places()]
        assert len(keys) == len(set(keys))

    def test_every_point_lies_in_the_valley(self):
        outside = [p.name for p in all_places() if point_regions(p.latitude, p.longitude) != {"valley"}]
        assert outside == []
        for p in all_places():
            assert 27.55 <= p.latitude <= 27.82, p.name
            assert 85.20 <= p.longitude <= 85.50, p.name

    def test_the_places_named_in_the_ticket_exist(self):
        for name in (
            "Patan", "Pulchowk", "Jawalakhel", "Kupondole", "Baneshwor", "Sanepa",
            "Jhamsikhel", "Lagankhel", "Thamel", "Boudha", "Gongabu", "Koteshwor",
            "Balkumari", "Satdobato", "Kathmandu", "Lalitpur", "Bhaktapur", "Kirtipur",
        ):
            assert name in PLACES, name

    def test_default_suggestions_are_all_in_the_file(self):
        assert all(name in PLACES for name in DEFAULT_SUGGESTIONS)


class TestPlausibleDistances:
    @pytest.mark.parametrize(
        "a, b, low, high",
        [
            ("Pulchowk", "Jawalakhel", 0.3, 2.0),
            ("Pulchowk", "Kupondole", 0.3, 1.5),
            ("Pulchowk", "Patan", 0.3, 1.8),
            ("Patan", "Lagankhel", 0.3, 1.5),
            ("Thamel", "Lazimpat", 0.8, 2.5),
            ("Baneshwor", "Koteshwor", 0.8, 2.0),
            ("Pulchowk", "Baneshwor", 2.0, 3.5),
            ("Pulchowk", "Kathmandu", 2.0, 3.5),
            ("Thamel", "Boudha", 3.5, 7.0),
            ("Kathmandu", "Bhaktapur", 10.0, 15.0),
            ("Pulchowk", "Godawari", 9.0, 13.0),
        ],
    )
    def test_well_known_neighbours_are_about_where_a_map_puts_them(self, a, b, low, high):
        assert low <= km(a, b) <= high, (a, b, km(a, b))


class TestPlacesWithin:
    def test_nearest_first_and_inside_the_radius(self):
        base = PLACES["Pulchowk"]
        rows = places_within(base.latitude, base.longitude, 3)

        distances = [d for _, d in rows]
        assert distances == sorted(distances)
        assert all(d <= 3 for d in distances)
        assert rows[0][0].name == "Pulchowk"

    def test_a_bigger_radius_only_adds_places(self):
        base = PLACES["Pulchowk"]
        small = {p.name for p, _ in places_within(base.latitude, base.longitude, 2)}
        large = {p.name for p, _ in places_within(base.latitude, base.longitude, 5)}
        assert small < large

    def test_a_point_far_from_the_valley_has_no_places(self):
        assert places_within(26.4525, 87.2718, 10) == []  # Biratnagar

    def test_the_boundary_is_inside(self):
        base = PLACES["Pulchowk"]
        exact = km("Pulchowk", "Jawalakhel")
        names = {p.name for p, _ in places_within(base.latitude, base.longitude, exact)}
        assert "Jawalakhel" in names


class TestSearch:
    def test_a_name_finds_the_place(self):
        assert search_places("pulchowk")[0][0].name == "Pulchowk"

    def test_case_spacing_and_punctuation_are_ignored(self):
        assert search_places("  PULCHOWK ")[0][0].name == "Pulchowk"
        assert search_places("Pulchowk, Lalitpur")[0][0].name == "Pulchowk"
        assert search_places("pulchowk   lalitpur")[0][0].name == "Pulchowk"

    def test_a_prefix_matches(self):
        assert [p.name for p, _ in search_places("jawa")] == ["Jawalakhel"]

    def test_a_later_word_of_the_name_matches(self):
        assert "Old Baneshwor" in [p.name for p, _ in search_places("old")]

    def test_an_exact_name_beats_a_longer_one(self):
        names = [p.name for p, _ in search_places("baneshwor")]
        assert names[0] == "Baneshwor"
        assert "Old Baneshwor" in names

    def test_a_city_lists_its_places_with_the_city_itself_first(self):
        found = search_places("Bhaktapur", limit=20)
        assert found[0][0].name == "Bhaktapur"
        assert {p.city for p, _ in found} == {"Bhaktapur"}

    def test_an_unknown_name_finds_nothing(self):
        assert search_places("Atlantis") == []

    def test_a_query_of_only_noise_words_is_treated_as_empty(self):
        assert [p.name for p, _ in search_places("city of nepal")] == []
        assert [p.name for p, _ in search_places("nepal")] == list(DEFAULT_SUGGESTIONS)

    def test_the_limit_applies(self):
        assert len(search_places("a", limit=3)) == 3

    def test_with_a_point_ties_sort_by_distance_and_distances_are_returned(self):
        thamel = PLACES["Thamel"]
        found = search_places("Kathmandu", near=(thamel.latitude, thamel.longitude), limit=20)
        # "Kathmandu" itself first, then the rest nearest first.
        assert found[0][0].name == "Kathmandu"
        rest = [d for _, d in found[1:]]
        assert rest == sorted(rest)
        assert all(d is not None for _, d in found)

    def test_without_a_point_the_distance_is_none(self):
        assert all(d is None for _, d in search_places("pulchowk"))

    def test_an_empty_search_without_a_point_lists_the_defaults(self):
        found = search_places("", limit=20)
        assert [p.name for p, _ in found] == list(DEFAULT_SUGGESTIONS)
        assert all(d is None for _, d in found)

    def test_an_empty_search_with_a_point_lists_the_nearest(self):
        base = PLACES["Pulchowk"]
        found = search_places(None, near=(base.latitude, base.longitude), limit=3)
        assert found[0][0].name == "Pulchowk"
        assert [d for _, d in found] == sorted(d for _, d in found)
        assert len(found) == 3
