"""Named places in the Kathmandu Valley: place search and "areas in range".

The list is a bundled file (``app/data/places_valley.json``), not a geocoding
service, so a therapist's base point and the areas shown for it are the same on
every device and need no third-party key. Coordinates are approximate
neighbourhood centres, good for a radius of a kilometre or more, not for a
house. Add a place by adding a row to the file.
"""

import json
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from app.services.coverage import haversine_km
from app.services.service_area_check import normalise_place

PLACES_FILE = Path(__file__).resolve().parent.parent / "data" / "places_valley.json"

# Shown for an empty search that has no point to sort by.
DEFAULT_SUGGESTIONS = (
    "Pulchowk",
    "Jawalakhel",
    "Kupondole",
    "Patan",
    "Baneshwor",
    "Thamel",
    "Boudha",
    "Bhaktapur",
)


@dataclass(frozen=True)
class Place:
    name: str
    city: str
    latitude: float
    longitude: float

    @property
    def label(self) -> str:
        """The text a therapist's base location carries: "Pulchowk, Lalitpur"."""
        return f"{self.name}, {self.city}"


@lru_cache(maxsize=1)
def all_places() -> tuple[Place, ...]:
    rows = json.loads(PLACES_FILE.read_text(encoding="utf-8"))
    return tuple(Place(r["name"], r["city"], r["lat"], r["lng"]) for r in rows)


def distance_to(place: Place, lat: float, lng: float) -> float:
    return haversine_km(lat, lng, place.latitude, place.longitude)


def places_within(lat: float, lng: float, radius_km: float) -> list[tuple[Place, float]]:
    """Every place within ``radius_km`` of the point, nearest first.

    The one list behind the "areas in your range" chips and the covered count.
    """
    found = [(p, distance_to(p, lat, lng)) for p in all_places()]
    found = [(p, d) for p, d in found if d <= radius_km]
    found.sort(key=lambda row: (row[1], row[0].name))
    return found


def _rank(query: str, place: Place) -> int | None:
    """0 best .. 4 weakest; None when the place does not match."""
    name = normalise_place(place.name) or ""
    label = normalise_place(place.label) or ""
    if query in (name, label):
        return 0
    if name.startswith(query):
        return 1
    if any(word.startswith(query) for word in name.split()):
        return 2
    if query in name:
        return 3
    if query in label:
        return 4
    return None


def search_places(
    text: str | None,
    near: tuple[float, float] | None = None,
    limit: int = 8,
) -> list[tuple[Place, float | None]]:
    """Places matching ``text`` (case, spacing and punctuation ignored).

    Best match first, then nearest to ``near`` when it is given, then by name.
    With no text: the nearest places to ``near``, or the default suggestions.
    The distance is None when there is no ``near``.
    """
    query = normalise_place(text) if text else None

    def distance(place: Place) -> float | None:
        return distance_to(place, *near) if near else None

    if query is None:
        if near:
            pool = sorted(all_places(), key=lambda p: (distance(p), p.name))
        else:
            by_name = {p.name: p for p in all_places()}
            pool = [by_name[n] for n in DEFAULT_SUGGESTIONS if n in by_name]
        return [(p, distance(p)) for p in pool[:limit]]

    ranked = []
    for place in all_places():
        rank = _rank(query, place)
        if rank is not None:
            d = distance(place)
            ranked.append((rank, d if d is not None else 0.0, place.name, place, d))
    ranked.sort(key=lambda row: row[:3])
    return [(row[3], row[4]) for row in ranked[:limit]]
