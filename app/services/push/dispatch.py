"""Turn a stored in-app notification into a push on the recipient's devices.

Push is a courtesy on top of the feed row, so nothing here may fail the caller:
`push_notification` swallows everything, and `schedule_push` hands it to the
event loop instead of awaiting it.
"""

import asyncio
import logging
from contextlib import asynccontextmanager
from contextvars import ContextVar

from prisma import Prisma
from prisma.enums import Role

from app.services.device_tokens import list_user_devices
from app.services.notification_events import (
    CATEGORY_BY_TYPE,
    NotificationCategory,
)
from app.services.notification_preferences import push_allowed
from app.services.push import get_push_provider
from app.services.push.base import PushMessage, PushProvider, PushStatus, token_hint

logger = logging.getLogger(__name__)

PUSH_TIMEOUT_SECONDS = 10.0

# One notification fans out to at most this many devices at a time, so a user
# with many tokens cannot take the shared worker-thread pool with them.
MAX_CONCURRENT_SENDS = 10

# Settlement writes notifications inside a DB transaction. A push task that
# starts there would read through the transaction client after it closed, so
# queue the work and start it only when the transaction is done.
_deferred: ContextVar[list | None] = ContextVar("deferred_pushes", default=None)


@asynccontextmanager
async def defer_pushes(db: Prisma):
    """Hold push scheduling until the enclosing transaction has committed."""
    token = _deferred.set([])
    try:
        yield
    finally:
        queued = _deferred.get()
        _deferred.reset(token)
    for notification in queued:
        schedule_push(db, notification)

# Only patients and therapists have the app; admins use the web dashboard.
PUSH_ROLES = (Role.PATIENT, Role.THERAPIST)

# An unregistered type can only come from the admin `POST /notifications`
# route; it is a message from the team, which is what ACCOUNT is for.
FALLBACK_CATEGORY = NotificationCategory.ACCOUNT

# Strong references: the event loop only keeps weak ones to running tasks.
_pending: set[asyncio.Task] = set()


def category_of(notification) -> NotificationCategory:
    return CATEGORY_BY_TYPE.get(notification.type, FALLBACK_CATEGORY)


def build_message(notification) -> PushMessage:
    category = category_of(notification)
    return PushMessage(
        title=notification.title,
        body=notification.body,
        data={
            "notificationId": notification.id,
            "type": str(notification.type),
            "refType": notification.refType or "",
            "refId": notification.refId or "",
            "category": category.value,
        },
        channel_id=category.value.lower(),
    )


async def _send_to_device(
    db: Prisma,
    provider: PushProvider,
    device,
    message: PushMessage,
    slots: asyncio.Semaphore,
) -> None:
    try:
        async with slots:
            result = await asyncio.wait_for(
                provider.send(device.token, message), PUSH_TIMEOUT_SECONDS
            )
        if result.status is PushStatus.INVALID_TOKEN:
            await db.devicetoken.delete_many(where={"id": device.id})
    except Exception:
        logger.exception("Push send failed for %s", token_hint(device.token))


async def push_notification(db: Prisma, notification) -> None:
    """Push one feed row to every device its recipient has registered."""
    try:
        user = await db.user.find_unique(where={"id": notification.userId})
        if user is None or user.role not in PUSH_ROLES:
            return
        devices = await list_user_devices(db, user.id)
        if not devices:
            return
        if not await push_allowed(db, user.id, category_of(notification)):
            return
        message = build_message(notification)
        provider = get_push_provider()
        slots = asyncio.Semaphore(MAX_CONCURRENT_SENDS)
        await asyncio.gather(
            *(
                _send_to_device(db, provider, device, message, slots)
                for device in devices
            )
        )
    except Exception:
        logger.exception(
            "Push dispatch failed",
            extra={"notificationId": getattr(notification, "id", None)},
        )


def schedule_push(db: Prisma, notification) -> None:
    """Start `push_notification` in the background and return immediately."""
    if notification is None:
        return
    queued = _deferred.get()
    if queued is not None:
        queued.append(notification)
        return
    coroutine = push_notification(db, notification)
    try:
        task = asyncio.create_task(coroutine)
    except RuntimeError:
        coroutine.close()
        logger.exception("Push not scheduled: no running event loop")
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def drain_pending(timeout: float = 5.0) -> None:
    """Wait for in-flight pushes on shutdown, then cancel whatever is left."""
    if not _pending:
        return
    tasks = set(_pending)
    _, unfinished = await asyncio.wait(tasks, timeout=timeout)
    for task in unfinished:
        task.cancel()
    await asyncio.gather(*unfinished, return_exceptions=True)
