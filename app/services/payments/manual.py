from .gateway import (
    COMPLETED,
    GatewayInitiation,
    GatewayVerification,
    PaymentGateway,
)


class ManualGateway(PaymentGateway):
    """Cash on visit -- the only off-gateway method that is still payable.

    No money moves through a gateway, so nothing here can prove a payment.
    Cash is settled by the visit being completed (cash_payments.py), or by an
    admin; `verify` is reachable only through the admin-only confirm path.
    Refunds of cash are handed back in person and recorded by an admin.
    """

    name = "manual"

    async def initiate(
        self, db, payment, payload: dict, *, request_ref: str | None = None
    ) -> GatewayInitiation:
        return GatewayInitiation(type="manual")

    async def verify(
        self, db, payment, params: dict, *, expected_ref: str | None = None
    ) -> GatewayVerification:
        return GatewayVerification(COMPLETED, ref="CASH")
