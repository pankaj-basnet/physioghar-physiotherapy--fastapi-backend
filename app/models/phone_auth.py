from pydantic import BaseModel, Field, field_validator

from app.models.auth import validate_password_strength

# The phone is deliberately not validated here: an unauthenticated endpoint must
# answer an invalid number exactly like an unknown one.


class PhoneRequest(BaseModel):
    phone: str = Field(max_length=32)


class PhoneCodeRequest(BaseModel):
    code: str = Field(max_length=32)


class PhoneLoginRequest(PhoneRequest, PhoneCodeRequest):
    pass


class PhoneResetPasswordRequest(PhoneLoginRequest):
    newPassword: str

    @field_validator("newPassword")
    @classmethod
    def _check_new_password(cls, value: str) -> str:
        return validate_password_strength(value)
