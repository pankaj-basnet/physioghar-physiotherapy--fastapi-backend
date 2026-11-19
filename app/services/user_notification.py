"""Per-user in-app notifications, for patients and therapists.

Separate from `notification.py`, which is the admin-wide feed: that one has no
`userId` and is addressed to whoever is on the admin dashboard, while these
rows belong to one person and drive their own notification screen.
"""
from prisma import Prisma


async def create_notification(
    db: Prisma,
    user_id: str,
    *,
    type: str,
    title: str,
    body: str,
    ref_type: str | None = None,
    ref_id: str | None = None,
):
    return await db.notification.create(
        data={
            "userId": user_id,
            "type": type,
            "title": title,
            "body": body,
            "refType": ref_type,
            "refId": ref_id,
        }
    )


async def list_notifications(db: Prisma, user_id: str, skip=0, limit=50):
    where = {"userId": user_id}
    items = await db.notification.find_many(
        where=where, skip=skip, take=limit, order={"createdAt": "desc"}
    )
    total = await db.notification.count(where=where)
    unread = await db.notification.count(where={**where, "readAt": None})
    return items, total, unread


async def mark_read(db: Prisma, user_id: str, notification_id: str):
    """Scoped by user so one account cannot mark another's notification."""
    from datetime import datetime, timezone

    found = await db.notification.find_first(
        where={"id": notification_id, "userId": user_id}
    )
    if not found:
        return None
    if found.readAt is not None:
        return found
    return await db.notification.update(
        where={"id": notification_id},
        data={"readAt": datetime.now(timezone.utc)},
    )


async def mark_all_read(db: Prisma, user_id: str) -> int:
    from datetime import datetime, timezone

    result = await db.notification.update_many(
        where={"userId": user_id, "readAt": None},
        data={"readAt": datetime.now(timezone.utc)},
    )
    return result


async def delete_session_notifications(db: Prisma, session_id: str) -> int:
    """Drop the feed rows a completed session raised.

    Used when an admin resets a completed visit back to ``SCHEDULED``: the
    completion and rating prompts describe a visit that no longer counted, and a
    reopened visit should not keep talking about the one that ended.
    """
    from datetime import datetime, timezone

    from app.services.notification_events import NotificationType

    result = await db.notification.delete_many(
        where={
            "refId": session_id,
            "type": {
                "in": [
                    NotificationType.SESSION_COMPLETED,
                    NotificationType.SESSION_RATE_REQUEST,
                    NotificationType.SESSION_CONFIRM_REQUEST,
                    NotificationType.SESSION_CONFIRMED,
                ]
            },
        }
    )
    return int(result) if isinstance(result, int) else 0
