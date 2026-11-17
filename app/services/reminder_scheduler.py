"""Runs the reminder pass once a minute for as long as the API is up.

The same tick also expires therapy packages whose validity has run out (see
`package_purchase.expire_overdue_packages`). That pass is idempotent too: each
purchase is claimed with a compare-and-set before anything happens to it.

The loop lives inside the API process: there is no separate worker to deploy.
That is safe with several processes because the pass claims each reminder in
the database before sending it (see `reminders.py`); two loops just race for
the same rows and one of them wins each.

A pass that raises is logged and the loop carries on, so a database blip costs
one minute of reminders, not the scheduler.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable

from prisma import Prisma

from app.config import settings
from app.database import db
from app.services.package_purchase import expire_overdue_packages
from app.services.reminders import run_completion_reminder_pass, run_reminder_pass

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 60

_task: asyncio.Task | None = None


async def reminder_loop(
    database: Prisma,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Run passes forever. Ends only when cancelled."""
    while True:
        try:
            sent = await run_reminder_pass(database)
            if sent:
                logger.info("visit reminders sent", extra={"count": sent})
        except Exception:
            logger.exception("reminder pass failed")
        # The therapist's "did this visit happen?" nudge (SCRUM-130) has its own
        # try, so neither pass can take the other down.
        try:
            nudged = await run_completion_reminder_pass(database)
            if nudged:
                logger.info("completion reminders sent", extra={"count": nudged})
        except Exception:
            logger.exception("completion reminder pass failed")

        try:
            expired = await expire_overdue_packages(database)
            if expired:
                logger.info("therapy packages expired", extra={"count": expired})
        except Exception:
            logger.exception("package expiry pass failed")
        await sleep(INTERVAL_SECONDS)


def start_reminder_scheduler() -> None:
    """Start the loop on the running event loop; a no-op when disabled or running."""
    global _task
    if not settings.reminders_enabled:
        logger.info("reminder scheduler disabled")
        return
    if _task is not None and not _task.done():
        return
    _task = asyncio.create_task(reminder_loop(db), name="reminder-scheduler")
    logger.info("reminder scheduler started")


async def stop_reminder_scheduler() -> None:
    """Cancel the loop and wait for it to finish."""
    global _task
    task, _task = _task, None
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    logger.info("reminder scheduler stopped")
