from .esewa import EsewaGateway
from .fonepay import FonepayGateway
from .gateway import (
    GATEWAY_METHODS,
    GatewayConfigError,
    PaymentGateway,
    normalize_method,
)
from .khalti import KhaltiGateway
from .manual import ManualGateway
from .stripe import StripeGateway

_GATEWAYS: dict[str, PaymentGateway] = {
    "esewa": EsewaGateway(),
    "khalti": KhaltiGateway(),
    "fonepay": FonepayGateway(),
    "stripe": StripeGateway(),
}

_MANUAL = ManualGateway()


def is_cash(method: str) -> bool:
    # Mirrors cash_payments.is_cash; imported from there it would be circular
    # (cash_payments imports this package for the state machine).
    return str(method or "").strip().upper() == "CASH"


class UnsupportedMethodGateway(PaymentGateway):
    """What a method with no rail resolves to. It refuses everything.

    "card", "paypal", "connectips" and unknown strings used to resolve to the
    manual gateway, whose verify says COMPLETED -- a booking paid "by card"
    was confirmed with no money taken.
    """

    name = "unsupported"

    def is_configured(self) -> bool:
        return False

    async def initiate(self, db, payment, payload, *, request_ref=None):
        raise GatewayConfigError("This payment method is not available.")

    async def verify(self, db, payment, params, *, expected_ref=None):
        raise GatewayConfigError("This payment method is not available.")


def get_gateway(method: str) -> PaymentGateway:
    """Return the rail for a payment method: a live gateway, the manual
    (cash) gateway, or one that refuses everything."""
    m = normalize_method(method)
    if m in GATEWAY_METHODS and m in _GATEWAYS:
        return _GATEWAYS[m]
    if is_cash(m):
        return _MANUAL
    return UnsupportedMethodGateway()


def is_payable_method(method: str) -> bool:
    """Can a patient pay with this right now? Cash, or a configured gateway."""
    m = normalize_method(method)
    if is_cash(m):
        return True
    gateway = _GATEWAYS.get(m)
    return bool(gateway and gateway.is_configured())


def all_gateways() -> dict[str, PaymentGateway]:
    return {**_GATEWAYS, "cash": _MANUAL}


async def shutdown_gateway_clients():
    """No persistent clients to close today (httpx clients are per-request)."""
