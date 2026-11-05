from pydantic import BaseModel, ConfigDict, Field


class PreferenceItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    category: str
    push: bool
    locked: bool


class PreferencesResponse(BaseModel):
    preferences: list[PreferenceItem]


class PreferenceUpdate(BaseModel):
    category: str = Field(min_length=1, max_length=32)
    push: bool


class PreferencesUpdateRequest(BaseModel):
    preferences: list[PreferenceUpdate] = Field(max_length=16)
