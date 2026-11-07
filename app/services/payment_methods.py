"""The payment methods an admin offers patients, from one place.

The list lives in the `payment-methods` setting, which admins edit from the
admin settings screen (on/off and order). Credentials never live here: a
gateway can only take money once its keys are set in the server's
environment (`registry.is_payable_method`). A method is offered only when it
is both enabled here and payable.
"""

import json
import logging

from prisma import Prisma

from app.services.payments.gateway import normalize_method
from app.services.settings import get_setting

logger = logging.getLogger(__name__)

PAYMENT_METHODS_KEY = "payment-methods"


async def load_payment_methods(db: Prisma) -> list[dict]:
    row = await get_setting(db, PAYMENT_METHODS_KEY)
    return json.loads(row.jsonValue) if row else []


async def is_method_enabled(db: Prisma, method: str) -> bool:
    """Has an admin switched this method off?

    Only an explicit `enabled: false` disables a method. With no list stored,
    or one that can't be read, booking behaves as before: whether the method
    can take money is still checked separately.
    """
    try:
        methods = await load_payment_methods(db)
        wanted = normalize_method(method)
        for m in methods:
            if normalize_method(m.get("id", "")) == wanted:
                return bool(m.get("enabled", True))
        return True
    except Exception:
        logger.exception("Could not read the payment methods; allowing %s", method)
        return True
