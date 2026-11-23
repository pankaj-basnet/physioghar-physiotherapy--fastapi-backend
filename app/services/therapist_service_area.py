"""A therapist's base point, radius and the named areas inside it."""

from prisma import Prisma

from app.models.base_location import AreaInRange, BaseLocation
from app.services.places import places_within
from app.services.service_area_check import therapist_radius_km

# The place the base point sits on is the base, not an area "in range".
BASE_PLACE_KM = 0.1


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
    areas = [
        AreaInRange(name=p.name, city=p.city, distanceKm=round(d, 1))
        for p, d in places_within(lat, lng, therapist_radius_km(therapist))
        if d > BASE_PLACE_KM
    ]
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
