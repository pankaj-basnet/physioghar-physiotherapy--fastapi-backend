from pydantic import BaseModel, Field, field_validator, model_validator

from app.models.visit_location import in_nepal

BASE_LABEL_MAX = 80
SERVICE_RADIUS_RANGE = (1, 100)
NOT_IN_NEPAL = "The service location must be in Nepal"


class PlaceItem(BaseModel):
    name: str
    city: str
    latitude: float
    longitude: float
    # Only when the search was given a point to measure from.
    distanceKm: float | None = None


class PlaceSearchResponse(BaseModel):
    items: list[PlaceItem]


class BaseLocation(BaseModel):
    # Null for a point set before labels existed (web or admin edit).
    label: str | None = None
    latitude: float
    longitude: float


class AreaInRange(BaseModel):
    name: str
    city: str
    # From the base to one decimal; the place's own centre is for its map dot.
    distanceKm: float
    latitude: float
    longitude: float


class AreasInRangeResponse(BaseModel):
    """What a radius around a point would cover (``GET /places/in-range``)."""

    areas: list[AreaInRange] = []
    areasCovered: int = 0


class TherapistServiceAreaResponse(BaseModel):
    """The saved base point, radius and the named areas inside that radius.

    ``areas`` and ``areasCovered`` come from one list, so the count can never
    disagree with the chips. ``baseLocation`` is null until a point is saved.
    """

    baseLocation: BaseLocation | None = None
    serviceRadiusKm: int | None = None
    areas: list[AreaInRange] = []
    areasCovered: int = 0


class TherapistServiceAreaUpdate(BaseModel):
    """All four fields, always: a service area is saved whole or not at all."""

    latitude: float = Field(allow_inf_nan=False)
    longitude: float = Field(allow_inf_nan=False)
    serviceRadiusKm: int = Field(ge=SERVICE_RADIUS_RANGE[0], le=SERVICE_RADIUS_RANGE[1])
    baseLocationLabel: str

    @field_validator("baseLocationLabel")
    @classmethod
    def _label(cls, value: str) -> str:
        label = " ".join(value.split())
        if not label:
            raise ValueError("Base location name is required")
        if len(label) > BASE_LABEL_MAX:
            raise ValueError(
                f"Base location name must be {BASE_LABEL_MAX} characters or fewer"
            )
        return label

    @model_validator(mode="after")
    def _point_in_nepal(self):
        if not in_nepal(self.latitude, self.longitude):
            raise ValueError(NOT_IN_NEPAL)
        return self
