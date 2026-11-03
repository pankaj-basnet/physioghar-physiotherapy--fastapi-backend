"""FCM registration tokens, one row per installed app.

A token belongs to exactly one account. Registering a token that already
exists re-assigns it to the caller: the previous owner signed out on that
phone, and the next sign-in must not leave them receiving someone else's push.
"""

from datetime import datetime, timezone

from prisma import Prisma

SUPPORTED_LOCALES = frozenset({"en", "ne"})
DEFAULT_LOCALE = "en"
MAX_DEVICES_PER_USER = 10


def normalize_locale(locale: str | None) -> str:
    return locale if locale in SUPPORTED_LOCALES else DEFAULT_LOCALE


async def register_device(
    db: Prisma,
    user_id: str,
    *,
    token: str,
    platform: str,
    locale: str | None = None,
    app_version: str | None = None,
):
    fields = {
        "userId": user_id,
        "platform": platform,
        "locale": normalize_locale(locale),
        "appVersion": app_version,
    }
    device = await db.devicetoken.upsert(
        where={"token": token},
        data={
            "create": {"token": token, **fields},
            "update": {**fields, "lastSeenAt": datetime.now(timezone.utc)},
        },
    )
    surplus = await db.devicetoken.find_many(
        where={"userId": user_id},
        order={"lastSeenAt": "desc"},
        skip=MAX_DEVICES_PER_USER,
    )
    if surplus:
        await db.devicetoken.delete_many(
            where={"id": {"in": [stale.id for stale in surplus]}}
        )
    return device


async def unregister_device(db: Prisma, user_id: str, token: str) -> None:
    """Idempotent, and scoped to the caller so one account cannot sign out another."""
    await db.devicetoken.delete_many(where={"token": token, "userId": user_id})


async def delete_user_devices(db: Prisma, user_id: str) -> None:
    await db.devicetoken.delete_many(where={"userId": user_id})


async def list_user_devices(db: Prisma, user_id: str):
    """Most recently seen first, so the head of the list is the user's current phone."""
    return await db.devicetoken.find_many(
        where={"userId": user_id}, order={"lastSeenAt": "desc"}
    )
