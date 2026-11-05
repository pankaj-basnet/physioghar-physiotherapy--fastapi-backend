from typing import Literal

from pydantic import BaseModel, Field


class GoogleAuthRequest(BaseModel):
    # The ID token (JWT) returned by Google Identity Services / native SDKs.
    credential: str = Field(..., min_length=1, max_length=4096)
    # Only used to refuse creating a therapist account via Google: therapists
    # must apply through the application flow. Existing accounts keep their role.
    role: Literal["PATIENT", "THERAPIST"] = "PATIENT"
    referralCode: str | None = Field(default=None, max_length=32)
