"""The platform fee a patient pays on top of a session, from one place.

QA found three answers to "what is the fee": admin settings said 15% (a
number typed into a form that never saved), the web checkout added 5% (a
constant in the page), and the app added nothing. The API also took whatever
fee the client sent. Now the percentage is a stored setting the admin edits,
every client reads it from GET /settings/platform-fee, and the booking route
works the fee out itself rather than trusting the request.
"""

import json
import logging

from prisma import Prisma

from app.services.settings import get_setting, upsert_setting

logger = logging.getLogger(__name__)

PLATFORM_FEE_KEY = "platform-fee"

#: What the web checkout charged before this was configurable, so nothing
#: changes for a patient until an admin decides otherwise.
DEFAULT_PERCENT = 5.0
MAX_PERCENT = 50.0


async def get_platform_fee_percent(db: Prisma) -> float:
    try:
        row = await get_setting(db, PLATFORM_FEE_KEY)
        if not row:
            return DEFAULT_PERCENT
        value = float(json.loads(row.jsonValue).get("percent", DEFAULT_PERCENT))
        return min(max(value, 0.0), MAX_PERCENT)
    except Exception:
        logger.exception("Could not read the platform fee; using the default")
        return DEFAULT_PERCENT


async def set_platform_fee_percent(db: Prisma, percent: float) -> float:
    await upsert_setting(db, PLATFORM_FEE_KEY, {"percent": percent})
    return percent


def platform_fee_for(session_fee: float, percent: float) -> float:
    """The fee in whole rupees, rounded half up -- what every screen shows."""
    return float(int(session_fee * percent / 100 + 0.5))
