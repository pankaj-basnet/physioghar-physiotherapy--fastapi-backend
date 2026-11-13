"""Can this therapist be booked for a home visit at this patient's place?

A booking is only allowed with a therapist who covers the patient's area. Two
signals decide it, from the most to the least exact:

1. Distance. When the booking carries a pinned point and the therapist has
   coordinates, the great-circle distance must be within the therapist's
   ``serviceRadiusKm`` (``DEFAULT_RADIUS_KM`` when they have not set one).
2. City. Otherwise the therapist's city must equal the patient's city,
   compared case-insensitively. Most therapists have no coordinates yet, and a
   patient who typed an address never pinned it, so without this the common
   "Biratnagar therapist for a Kathmandu patient" booking would go through.

Missing data never blocks a booking: if either side has no usable city (or
coordinates, for the distance rule) the answer is "allowed". A blocked
patient with no explanation is worse than an out-of-area visit the
therapist can decline.

Clinic visits and information-only therapists are not home visits, so the
rule does not apply to them.
"""

from app.services.coverage import haversine_km

DEFAULT_RADIUS_KM = 15

OUTSIDE_AREA_CODE = "OUTSIDE_SERVICE_AREA"
OUTSIDE_AREA_MESSAGE = (
    "This therapist doesn't cover your area. Please choose a therapist near you."
)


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


def _clean_city(value) -> str | None:
    """A comparable city, or None when there is nothing to compare."""
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split()).casefold()
    return cleaned or None


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _radius_km(therapist) -> float:
    radius = _number(getattr(therapist, "serviceRadiusKm", None))
    return radius if radius and radius > 0 else float(DEFAULT_RADIUS_KM)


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
    return distance <= _radius_km(therapist), distance


def check_in_service_area(
    therapist,
    patient_city: str | None,
    lat: float | None = None,
    lng: float | None = None,
) -> tuple[bool, float | None]:
    """(allowed, distance_km); the distance is None unless it was measured."""
    covers, distance = distance_coverage(therapist, lat, lng)
    if covers is not None:
        return covers, distance

    mine = _clean_city(patient_city)
    theirs = _clean_city(getattr(therapist, "city", None))
    if mine is None or theirs is None:
        return True, None
    return mine == theirs, None


async def patient_city(db, patient_id: str | None) -> str | None:
    """The patient's city: their profile's, else the account's."""
    if not patient_id:
        return None
    profile = await db.patientprofile.find_unique(where={"userId": patient_id})
    city = _clean_city(getattr(profile, "city", None))
    if city:
        return getattr(profile, "city").strip()
    user = await db.user.find_unique(where={"id": patient_id})
    city = _clean_city(getattr(user, "city", None))
    return getattr(user, "city").strip() if city else None


async def ensure_in_service_area(db, therapist, data: dict) -> None:
    """Raise ServiceAreaError if a home visit is outside the therapist's area."""
    if data.get("type", "HOME_VISIT") != "HOME_VISIT":
        return
    if getattr(therapist, "listingType", None) == "INFO_ONLY":
        return

    lat, lng = data.get("latitude"), data.get("longitude")
    has_pin = lat is not None and lng is not None
    covers, distance = distance_coverage(therapist, lat, lng) if has_pin else (None, None)
    if covers is not None:
        if not covers:
            raise ServiceAreaError(distance)
        return

    # No usable pin or no therapist coordinates: fall back to the city. Only
    # hit the database for it when the therapist has a city to compare to.
    if _clean_city(getattr(therapist, "city", None)) is None:
        return
    city = await patient_city(db, data.get("patientId"))
    allowed, _ = check_in_service_area(therapist, city)
    if not allowed:
        raise ServiceAreaError()
