"""Which kinds of push a user has switched off.

Preferences are per category (see `NotificationCategory`). A user with no rows
has everything on, so nothing is written until someone turns a category off.
The in-app feed is unaffected: a preference only decides whether a push goes
out. BOOKINGS, PAYMENTS and ACCOUNT are locked on -- they carry things a user
must not miss, such as a changed visit time or a refund decision -- so they
always read as on and are never looked up.
"""

from dataclasses import dataclass

from prisma import Prisma

from app.services.notification_events import NotificationCategory

LOCKED_CATEGORIES = frozenset(
    {
        NotificationCategory.BOOKINGS,
        NotificationCategory.PAYMENTS,
        NotificationCategory.ACCOUNT,
    }
)


class PreferenceError(ValueError):
    """A requested change is not allowed; the message is safe to show."""


@dataclass(frozen=True)
class Preference:
    category: NotificationCategory
    push: bool
    locked: bool


async def get_preferences(db: Prisma, user_id: str) -> list[Preference]:
    """Every category in contract order; categories without a row are on."""
    rows = await db.notificationpreference.find_many(where={"userId": user_id})
    switched_off = {row.category for row in rows if not row.push}
    return [
        Preference(
            category=category,
            push=category in LOCKED_CATEGORIES or category.value not in switched_off,
            locked=category in LOCKED_CATEGORIES,
        )
        for category in NotificationCategory
    ]


async def set_preferences(
    db: Prisma, user_id: str, updates: list[tuple[str, bool]]
) -> list[Preference]:
    """Apply category switches and return the full set.

    The whole request is checked before anything is written, so a bad entry
    leaves the stored preferences as they were. Asking for a locked category
    to stay on is accepted and not stored; asking to switch it off is refused.
    """
    wanted: dict[NotificationCategory, bool] = {}
    for name, push in updates:
        try:
            category = NotificationCategory(name)
        except ValueError:
            raise PreferenceError(f"Unknown category: {name}") from None
        if category in LOCKED_CATEGORIES and not push:
            raise PreferenceError(f"{category.value} notifications cannot be turned off")
        wanted[category] = push

    for category, push in wanted.items():
        if category in LOCKED_CATEGORIES:
            continue
        await db.notificationpreference.upsert(
            where={"userId_category": {"userId": user_id, "category": category.value}},
            data={
                "create": {"userId": user_id, "category": category.value, "push": push},
                "update": {"push": push},
            },
        )
    return await get_preferences(db, user_id)


async def push_allowed(db: Prisma, user_id: str, category: NotificationCategory) -> bool:
    """Whether the user wants pushes of this category. One query, none if locked."""
    if category in LOCKED_CATEGORIES:
        return True
    row = await db.notificationpreference.find_unique(
        where={"userId_category": {"userId": user_id, "category": category.value}}
    )
    return row is None or row.push is not False
