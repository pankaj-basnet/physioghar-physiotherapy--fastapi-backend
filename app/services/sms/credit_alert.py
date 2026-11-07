"""Tell the operator, in the logs, when the Sparrow balance runs low.

There is no scheduler: a successful send triggers the check in the background.
The provider is asked at most every 10 minutes and the ERROR line repeats at
most once an hour, per process.
"""

import asyncio
import logging
import time

from app.config import settings
from app.services.sms.base import SmsProvider

logger = logging.getLogger(__name__)

CHECK_INTERVAL_SECONDS = 600
ALERT_INTERVAL_SECONDS = 3600

_clock = time.monotonic
_last_check: float | None = None
_last_alert: float | None = None

# Strong references: the event loop only keeps weak ones to running tasks.
_pending: set[asyncio.Task] = set()


def reset_state() -> None:
    global _last_check, _last_alert
    _last_check = None
    _last_alert = None


async def check_low_credit(provider: SmsProvider) -> None:
    global _last_check, _last_alert
    now = _clock()
    if _last_check is not None and now - _last_check < CHECK_INTERVAL_SECONDS:
        return
    _last_check = now

    credits = await provider.credits()
    if credits is None or credits >= settings.sms_low_credit_threshold:
        return
    if _last_alert is not None and now - _last_alert < ALERT_INTERVAL_SECONDS:
        return
    _last_alert = now
    logger.error(
        "SMS credits low: %s left, threshold %s. Top up the Sparrow account.",
        credits,
        settings.sms_low_credit_threshold,
    )


async def _run(provider: SmsProvider) -> None:
    try:
        await check_low_credit(provider)
    except Exception:
        logger.exception("SMS credit check failed")


def schedule_low_credit_check(provider: SmsProvider) -> None:
    """Fire and forget: the caller's request never waits for the balance."""
    task = asyncio.create_task(_run(provider))
    _pending.add(task)
    task.add_done_callback(_pending.discard)
