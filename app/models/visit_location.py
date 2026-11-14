from pydantic import BaseModel, Field, model_validator

# A generous box around Nepal, not the border: a point a few kilometres into
# India near a border town is still accepted. It is there to refuse a swapped
# latitude/longitude pair, a (0, 0) from a failed fix, or a mocked location.
NEPAL_LAT = (26.3, 30.5)
NEPAL_LNG = (80.0, 88.3)


def in_nepal(latitude: float, longitude: float) -> bool:
    return (
        NEPAL_LAT[0] <= latitude <= NEPAL_LAT[1]
        and NEPAL_LNG[0] <= longitude <= NEPAL_LNG[1]
    )


class VisitLocation(BaseModel):
    """Where a home visit is: an optional pinned point and landmark note.

    Shared by both booking requests so the rule is stated once. The typed
    ``address`` stays required -- this adds to it, it does not replace it.
    """

    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    landmark: str | None = Field(default=None, max_length=300)
    # The patient's answer to OUTSIDE_SERVICE_AREA: send the request anyway. The
    # booking is then created flagged `outsideServiceArea`; it changes nothing
    # for a booking the therapist covers.
    allowOutsideArea: bool = False

    @model_validator(mode="after")
    def _point_is_whole_and_in_nepal(self):
        if (self.latitude is None) != (self.longitude is None):
            raise ValueError("latitude and longitude must be sent together")
        if self.latitude is not None and not in_nepal(self.latitude, self.longitude):
            raise ValueError("The pinned location must be in Nepal")
        if self.landmark is not None:
            self.landmark = self.landmark.strip() or None
        return self
