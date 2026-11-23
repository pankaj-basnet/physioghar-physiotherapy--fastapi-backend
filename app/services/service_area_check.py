"""Can this therapist be booked for a home visit at this patient's place?

A home visit outside the therapist's area is not refused outright: it is
*flagged*. The booking routes answer 422 ``OUTSIDE_SERVICE_AREA`` the first
time, and the patient can send the same request again with
``allowOutsideArea`` set, which creates it with ``Session.outsideServiceArea``
true so the therapist can see it and decline.

The decision is one function, ``coverage_decision``, used by the booking check,
by the therapist list's ``covers`` and by the coverage map. The therapist covers
the patient if ANY known signal says so; the visit is outside only when at
least one signal was usable and ALL usable signals say no. With no usable
signal the answer is "covered", so missing data never blocks a booking.

One exception: a therapist who saved a service area (base point AND radius, see
``therapist_service_area``) and a patient who pinned a point let the distance
decide alone, so the radius the therapist chose is the radius that applies.
Only an admin link can still say yes.

Signals:

a. Admin link. The patient's area matches the name of an active
   ``ServiceArea`` that is linked to the therapist (``TherapistServiceArea``),
   the same links the coverage map counts. Needs a database lookup, so only
   ``ensure_in_service_area`` and the listing do it; positive-only.
b. Distance. A pinned point and therapist coordinates: within the therapist's
   ``serviceRadiusKm`` (``DEFAULT_RADIUS_KM`` when they have not set one).
   Authoritative when the therapist set both a base point and a radius.
c. Place. The patient's place text and the therapist's city resolve to the
   same region (``REGIONS``: the Kathmandu Valley is one) or to the same
   normalised name. The patient's place is free text ("Baneshwor,
   Kathmandu"), so it is split into parts and any part may match.

Clinic visits and information-only therapists are not home visits, so the rule
does not apply to them.
"""

import re
import unicodedata

from app.services.coverage import haversine_km

# The valley is ~20 km across, so a 15 km radius refused same-city bookings.
DEFAULT_RADIUS_KM = 25

OUTSIDE_AREA_CODE = "OUTSIDE_SERVICE_AREA"
OUTSIDE_AREA_MESSAGE = (
    "This therapist doesn't cover your area. Please choose a therapist near you."
)

# Places that count as one region. Two places in the same set match each other;
# anything not listed matches only by an equal normalised name. Extend here.
VALLEY = frozenset(
    {
        "kathmandu",
        "ktm",
        "lalitpur",
        "patan",
        "bhaktapur",
        "kirtipur",
        "thimi",
        "madhyapur thimi",
        "budhanilkantha",
        "tokha",
        "gokarneshwar",
        "kageshwari manohara",
        "changunarayan",
        "chandragiri",
        "tarakeshwar",
        "nagarjun",
        "dakshinkali",
        "godawari",
        "mahalaxmi",
        "suryabinayak",
        "kathmandu valley",
    }
)
REGIONS = {"valley": VALLEY}

# A point inside this circle is in the valley, however its owner spelled the
# place. Centre is Kathmandu (Ratna Park); the radius reaches Changunarayan and
# Dakshinkali and stops short of Dhulikhel, Banepa and Nagarkot.
VALLEY_CENTRE = (27.7172, 85.3240)
VALLEY_RADIUS_KM = 22

# Cities outside every region. They are not used to match anything but a
# therapist in the same city; they only let the word scan notice that a text
# names two different places ("Kathmandu Pokhara Highway") and so says nothing.
KNOWN_OUTSIDE = frozenset(
    {
        "pokhara",
        "biratnagar",
        "chitwan",
        "bharatpur",
        "butwal",
        "bhairahawa",
        "birgunj",
        "dharan",
        "hetauda",
        "janakpur",
        "nepalgunj",
        "dhangadhi",
        "itahari",
        "dhulikhel",
        "banepa",
        "damak",
    }
)
_KNOWN_PLACES = VALLEY | KNOWN_OUTSIDE
_MAX_PLACE_WORDS = max(len(name.split()) for name in _KNOWN_PLACES)

# Words that say nothing about which place it is.
_NOISE_PHRASES = ("sub metropolitan", "sub-metropolitan")
_NOISE_WORDS = frozenset(
    {
        "nepal",
        "metropolitan",
        "municipality",
        "city",
        "district",
        "province",
        "bagmati",
    }
)
# Free text is split on commas, slashes and a spaced dash ("Patan - Lalitpur").
_PART_SPLIT = re.compile(r"[,;/\n]|\s-\s|\s–\s")


class ServiceAreaError(ValueError):
    """The therapist does not cover the patient's area.

    A ValueError so a caller that does not know about it still turns it into a
    400 rather than a 500; the booking routes catch it first and answer 422.
    """

    def __init__(self, distance_km: float | None = None):
        super().__init__(OUTSIDE_AREA_MESSAGE)
        self.distance_km = distance_km


def outside_area_detail() -> dict:
    """The HTTPException detail for a refused booking.

    A dict, so the real error handler sends ``message`` at the top level and
    the whole thing under ``detail`` (``detail.code`` is what clients match).
    """
    return {"code": OUTSIDE_AREA_CODE, "message": OUTSIDE_AREA_MESSAGE}


def _squash(text: str) -> str:
    """Casefolded, punctuation turned into spaces (letters and marks kept)."""
    folded = text.casefold()
    for phrase in _NOISE_PHRASES:
        folded = folded.replace(phrase, " ")
    kept = [
        ch if ch.isalnum() or unicodedata.category(ch).startswith("M") else " "
        for ch in folded
    ]
    return " ".join("".join(kept).split())


def normalise_place(value) -> str | None:
    """One place name in comparable form, or None when nothing is left."""
    if not isinstance(value, str):
        return None
    words = [w for w in _squash(value).split() if w not in _NOISE_WORDS]
    # "Lalitpur Valley" is Lalitpur: drop a trailing "valley" after a known city.
    if len(words) > 1 and words[-1] == "valley":
        head = " ".join(words[:-1])
        if head in VALLEY:
            words = words[:-1]
    return " ".join(words) or None


def _scan_words(text: str) -> list[str]:
    """Known places named as whole words in text with no commas between them.

    Longest names first, so "madhyapur thimi" is one place, not "thimi" plus
    leftovers. Only whole words count: "kathmanduville" names nothing.
    """
    words = [w for w in _squash(text).split() if w not in _NOISE_WORDS]
    found: list[str] = []
    i = 0
    while i < len(words):
        for size in range(min(_MAX_PLACE_WORDS, len(words) - i), 0, -1):
            name = " ".join(words[i : i + size])
            if name in _KNOWN_PLACES:
                if name not in found:
                    found.append(name)
                i += size
                break
        else:
            i += 1
    return found


def place_parts(value) -> list[str]:
    """The places named in free text, normalised: "Baneshwor, Kathmandu" gives
    ["baneshwor", "kathmandu"].

    Commas (and slashes, spaced dashes) separate places first. When none of
    those parts is a known place ("Baneshwor Kathmandu"), the words are
    scanned for known places as a fallback. A text that names places from more
    than one region ("Kathmandu Pokhara Highway") is ambiguous, so the scan
    adds nothing for it. Empty when there is nothing to compare.
    """
    if not isinstance(value, str):
        return []
    parts = []
    for raw in _PART_SPLIT.split(value):
        part = normalise_place(raw)
        if part and part not in parts:
            parts.append(part)
    if not any(p in _KNOWN_PLACES for p in parts):
        found = _scan_words(value)
        in_valley = [f for f in found if f in VALLEY]
        elsewhere = [f for f in found if f not in VALLEY]
        if found and not (in_valley and elsewhere) and len(set(elsewhere)) <= 1:
            parts += [f for f in found if f not in parts]
    return parts


def _regions_of(parts) -> set[str]:
    return {name for name, members in REGIONS.items() if any(p in members for p in parts)}


def point_regions(lat, lng) -> set[str]:
    """The regions a point lies in; empty when there is no usable point."""
    distance = haversine_km(_number(lat), _number(lng), *VALLEY_CENTRE)
    return {"valley"} if distance is not None and distance <= VALLEY_RADIUS_KM else set()


def places_match(patient_parts, therapist_parts) -> bool:
    """Same normalised name, or both in one region."""
    if set(patient_parts) & set(therapist_parts):
        return True
    return bool(_regions_of(patient_parts) & _regions_of(therapist_parts))


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def therapist_radius_km(therapist) -> float:
    radius = _number(getattr(therapist, "serviceRadiusKm", None))
    return radius if radius and radius > 0 else float(DEFAULT_RADIUS_KM)


def _chose_own_area(therapist) -> bool:
    """A base point and a radius the therapist saved: their radius is binding."""
    return (
        _number(getattr(therapist, "latitude", None)) is not None
        and _number(getattr(therapist, "longitude", None)) is not None
        and (_number(getattr(therapist, "serviceRadiusKm", None)) or 0) > 0
    )


def distance_coverage(
    therapist, lat: float | None, lng: float | None
) -> tuple[bool | None, float | None]:
    """(covers, distance_km) from the point alone; (None, None) if unknown."""
    lat, lng = _number(lat), _number(lng)
    t_lat = _number(getattr(therapist, "latitude", None))
    t_lng = _number(getattr(therapist, "longitude", None))
    distance = haversine_km(lat, lng, t_lat, t_lng)
    if distance is None:
        return None, None
    return distance <= therapist_radius_km(therapist), distance


def coverage_decision(
    therapist,
    patient_places=(),
    lat: float | None = None,
    lng: float | None = None,
    linked_areas=(),
    extra_places=(),
) -> tuple[bool | None, float | None]:
    """(covers, distance_km) from every signal the caller could gather.

    ``patient_places`` are the patient's own place texts (profile or account
    city, or the ``patientCity`` query). ``extra_places`` are weaker free text,
    such as the booking address: they can make a place match, but alone they
    only count as evidence of *being* somewhere when they name a known region,
    because "House 12" says nothing. ``linked_areas`` are the names of the
    therapist's active admin-linked service areas.

    ``covers`` is None when no signal was usable; ``distance_km`` is only set
    when it was measured. An admin link says yes first; then, for a therapist
    with a saved service area and a pinned point, the distance decides alone;
    otherwise any usable signal saying yes covers.
    """
    primary = [p for text in patient_places for p in place_parts(text)]
    extra = [p for text in extra_places for p in place_parts(text)]
    patient = primary + [p for p in extra if p not in primary]

    # a. admin link: positive-only.
    if patient:
        for name in linked_areas:
            if set(place_parts(name)) & set(patient):
                return True, None

    # b. distance. With a saved service area and a pinned point it is the answer.
    covers, distance = distance_coverage(therapist, lat, lng)
    if covers is not None and _chose_own_area(therapist):
        return covers, distance

    verdicts: list[bool] = []
    if covers is not None:
        verdicts.append(covers)

    # c. place: the patient's words, or the region their point lies in.
    theirs = place_parts(getattr(therapist, "city", None))
    pinned = point_regions(lat, lng)
    if theirs and (primary or _regions_of(extra) or pinned):
        verdicts.append(
            places_match(patient, theirs) or bool(pinned & _regions_of(theirs))
        )

    if not verdicts:
        return None, distance
    return any(verdicts), distance


def check_in_service_area(
    therapist,
    patient_city: str | None,
    lat: float | None = None,
    lng: float | None = None,
) -> tuple[bool, float | None]:
    """(allowed, distance_km), without the database; the distance is None
    unless it was measured. Admin links are only known to the async callers."""
    covers, distance = coverage_decision(therapist, [patient_city], lat, lng)
    return covers is not False, distance


async def patient_city(db, patient_id: str | None) -> str | None:
    """The patient's city: their profile's, else the account's."""
    if not patient_id:
        return None
    profile = await db.patientprofile.find_unique(where={"userId": patient_id})
    city = normalise_place(getattr(profile, "city", None))
    if city:
        return getattr(profile, "city").strip()
    user = await db.user.find_unique(where={"id": patient_id})
    city = normalise_place(getattr(user, "city", None))
    return getattr(user, "city").strip() if city else None


def _rows(value) -> list:
    return list(value) if isinstance(value, (list, tuple)) else []


async def linked_area_names(db, therapist_ids) -> dict[str, list[str]]:
    """therapistId -> names of the active service areas the admin linked."""
    ids = [i for i in therapist_ids if i]
    if not ids:
        return {}
    rows = _rows(
        await db.therapistservicearea.find_many(
            where={"therapistId": {"in": ids}}, include={"serviceArea": True}
        )
    )
    names: dict[str, list[str]] = {}
    for row in rows:
        area = getattr(row, "serviceArea", None)
        if area is None or getattr(area, "status", "Active") != "Active":
            continue
        name = getattr(area, "name", None)
        if isinstance(name, str) and name.strip():
            names.setdefault(row.therapistId, []).append(name)
    return names


async def outside_service_area(db, therapist, data: dict) -> tuple[bool, float | None]:
    """(outside, distance_km) for a booking; never raises on missing data."""
    if data.get("type", "HOME_VISIT") != "HOME_VISIT":
        return False, None
    if getattr(therapist, "listingType", None) == "INFO_ONLY":
        return False, None

    lat, lng = data.get("latitude"), data.get("longitude")
    if lat is None or lng is None:
        lat = lng = None
    address = data.get("address")
    extra = [address] if isinstance(address, str) else []

    # Cheapest first: a point inside the radius needs no lookup at all, then
    # the patient's place against the city, and only then the admin links.
    covers, distance = distance_coverage(therapist, lat, lng)
    if covers is True:
        return False, distance
    city = await patient_city(db, data.get("patientId"))
    covers, distance = coverage_decision(therapist, [city], lat, lng, extra_places=extra)
    if covers is True:
        return False, distance

    if city or any(place_parts(a) for a in extra):
        names = await linked_area_names(db, [getattr(therapist, "id", None)])
        covers, distance = coverage_decision(
            therapist,
            [city],
            lat,
            lng,
            linked_areas=names.get(getattr(therapist, "id", None), []),
            extra_places=extra,
        )
    return covers is False, distance


async def ensure_in_service_area(db, therapist, data: dict) -> bool:
    """Whether the booking is outside the area (the ``outsideServiceArea`` flag).

    Raises ServiceAreaError when it is outside and the request did not set
    ``allowOutsideArea``; returns True when it is outside and allowed, False
    when covered, not a home visit, or there was nothing to judge by.
    """
    outside, distance = await outside_service_area(db, therapist, data)
    if outside and not data.get("allowOutsideArea"):
        raise ServiceAreaError(distance)
    return outside
