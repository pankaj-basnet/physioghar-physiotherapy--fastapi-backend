from datetime import datetime
from pydantic import BaseModel, model_validator

from app.models.product import ProductResponse


class CartItemCreate(BaseModel):
    productId: str
    type: str = "BUY"
    rentalDays: int | None = None
    quantity: int = 1

    @model_validator(mode="after")
    def require_rental_days_for_rent(self):
        if self.type == "RENT" and self.rentalDays is None:
            raise ValueError("rentalDays is required when type is RENT")
        return self


class CartItemUpdate(BaseModel):
    quantity: int | None = None
    rentalDays: int | None = None
    type: str | None = None


class CartItemResponse(BaseModel):
    id: str
    userId: str
    productId: str
    product: ProductResponse
    type: str
    quantity: int
    rentalDays: int | None
    createdAt: datetime
    updatedAt: datetime

    class Config:
        from_attributes = True


class CartResponse(BaseModel):
    items: list[CartItemResponse]
    total: float
    deliveryFee: float
    grandTotal: float
