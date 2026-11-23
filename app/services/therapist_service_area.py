"""A therapist's base point, radius and the named areas inside it."""

from prisma import Prisma

from app.models.base_location import AreaInRange, BaseLocation
from app.services.places import places_within
from app.services.service_area_check import therapist_radius_km

# The place the base point sits on is the base, not an area "in range".
BASE_PLACE_KM = 0.1


def areas_in_range(lat: float, lng: float, radius_km: float) -> list[AreaInRange]:
    """The named places inside the radius, nearest first: the one list behind
    the chips and the covered count, for a saved area and for a preview alike.

    A place is in when its distance *as shown* (one decimal) is within the
    radius, so a client can narrow this list to a smaller radius and get the
    list the server would return for it.
    """
    areas = []
    for place, distance in places_within(lat, lng, radius_km + 0.05):
        shown = round(distance, 1)
        if distance > BASE_PLACE_KM and shown <= radius_km:
            areas.append(
                AreaInRange(
                    name=place.name,
                    city=place.city,
                    distanceKm=shown,
                    latitude=place.latitude,
                    longitude=place.longitude,
                )
            )
    return areas


def service_area_payload(therapist) -> dict:
    """The ``TherapistServiceAreaResponse`` for a therapist row.

    A point without a radius is judged by ``DEFAULT_RADIUS_KM``, as booking
    does, so the areas listed are the ones the coverage rule would use.
    """
    lat = getattr(therapist, "latitude", None)
    lng = getattr(therapist, "longitude", None)
    if lat is None or lng is None:
        return {
            "baseLocation": None,
            "serviceRadiusKm": getattr(therapist, "serviceRadiusKm", None),
            "areas": [],
            "areasCovered": 0,
        }
    areas = areas_in_range(lat, lng, therapist_radius_km(therapist))
    return {
        "baseLocation": BaseLocation(
            label=getattr(therapist, "baseLocationLabel", None),
            latitude=lat,
            longitude=lng,
        ),
        "serviceRadiusKm": getattr(therapist, "serviceRadiusKm", None),
        "areas": areas,
        "areasCovered": len(areas),
    }


def moves_base_point(therapist, changes: dict) -> bool:
    """Whether ``changes`` put the base point somewhere else.

    Sending back the stored coordinates (the web form does) moves nothing and
    must keep the label.
    """
    return any(
        key in changes and changes[key] != getattr(therapist, key, None)
        for key in ("latitude", "longitude")
    )


async def get_service_area(db: Prisma, user_id: str) -> dict | None:
    therapist = await db.therapist.find_unique(where={"userId": user_id})
    return service_area_payload(therapist) if therapist else None


async def save_service_area(db: Prisma, user_id: str, data: dict) -> dict | None:
    """Writes point, radius and label in one statement; None if no therapist row."""
    if not await db.therapist.find_unique(where={"userId": user_id}):
        return None
    updated = await db.therapist.update(
        where={"userId": user_id},
        data={
            "latitude": data["latitude"],
            "longitude": data["longitude"],
            "serviceRadiusKm": data["serviceRadiusKm"],
            "baseLocationLabel": data["baseLocationLabel"],
        },
    )
    return service_area_payload(updated)
