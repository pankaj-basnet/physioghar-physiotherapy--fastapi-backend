"""Fonepay -- not integrated yet.

Fonepay's merchant API documentation and credentials are issued during
merchant onboarding and are not public. The third-party samples that exist
disagree with each other (an HMAC-SHA512 "DV" redirect scheme vs. an
RSA-signed v2 third-party API), so implementing from them would mean guessing
at a payment protocol. This class holds the slot in the registry and refuses
every operation until the official documents are in hand. It is never treated
as manual: a booking can not be marked paid through it.
"""

from app import settings

from .gateway import GatewayConfigError, PaymentGateway


class FonepayGateway(PaymentGateway):
    name = "fonepay"
    currencies = ("NPR",)

    def is_configured(self) -> bool:
        return False

    def mode(self) -> str:
        return "live" if settings.fonepay_env == "live" else "test"

    def _refuse(self):
        raise GatewayConfigError(
            "Fonepay is not available yet — the integration needs Fonepay's "
            "merchant documentation and credentials."
        )

    async def initiate(self, db, payment, payload, *, request_ref=None):
        self._refuse()

    async def verify(self, db, payment, params, *, expected_ref=None):
        self._refuse()
