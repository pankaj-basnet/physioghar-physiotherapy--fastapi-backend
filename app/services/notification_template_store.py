"""Where notification copy comes from at send time, and where admins change it.

Resolution order for a recipient's locale `l`:

1. the admin override for `(type, audience, l)`,
2. the admin override for `(type, audience, "en")`,
3. the default in code (`notification_templates.DEFAULT_TEMPLATES`).

The override tables are tiny (a few dozen rows at most) and read on every
notification, so they are loaded whole and cached in-process for
`CACHE_TTL_SECONDS`. Every write invalidates the cache of the process that
served it; other API processes pick the change up when their copy expires.
A database failure while reading is never fatal: the defaults are used and the
failed read is not cached.
"""

import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from prisma import Prisma

from app.models.notification_template import (
    DefaultCopyResponse,
    LocaleCopyResponse,
    NotificationTemplateResponse,
    PlaceholderResponse,
)
from app.services.device_tokens import (
    DEFAULT_LOCALE,
    SUPPORTED_LOCALES,
    normalize_locale,
)
from app.services.notification_events import NotificationType
from app.services.notification_templates import (
    DEFAULT_TEMPLATES,
    Audience,
    TemplateDef,
    render_template,
)

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 60

# English first: it is the fallback every other locale resolves to.
LOCALES = (DEFAULT_LOCALE, *sorted(SUPPORTED_LOCALES - {DEFAULT_LOCALE}))


@dataclass(frozen=True)
class Override:
    title: str
    body: str
    updated_at: datetime | None


@dataclass(frozen=True)
class Overrides:
    """One consistent read of both override tables."""

    templates: dict[tuple[str, str, str], Override]
    # The admin's explicit push switch per (type, audience); a type with no row
    # follows its template's `push_default`.
    push: dict[tuple[str, str], bool]

    def resolve(self, definition: TemplateDef, locale: str) -> tuple[str, str]:
        key = (str(definition.type), str(definition.audience))
        for candidate in (locale, DEFAULT_LOCALE):
            override = self.templates.get((*key, candidate))
            if override:
                return override.title, override.body
        return definition.title, definition.body

    def push_enabled(self, definition: TemplateDef) -> bool:
        key = (str(definition.type), str(definition.audience))
        return self.push.get(key, definition.push_default)


_EMPTY = Overrides(templates={}, push={})

_cache: tuple[float, Overrides] | None = None


def invalidate_cache() -> None:
    global _cache
    _cache = None


async def read_overrides(db: Prisma) -> Overrides:
    """Read both tables now (refreshing the cache). Raises on database errors."""
    global _cache
    rows = await db.notificationtemplate.find_many()
    settings = await db.notificationtypesetting.find_many()
    loaded = Overrides(
        templates={
            (row.type, row.audience, row.locale): Override(
                row.title, row.body, row.updatedAt
            )
            for row in rows
        },
        push={(row.type, row.audience): row.pushEnabled for row in settings},
    )
    _cache = (time.monotonic(), loaded)
    return loaded


async def load_overrides(db: Prisma) -> Overrides:
    """The cached overrides; defaults when the database cannot be read."""
    if _cache and time.monotonic() - _cache[0] < CACHE_TTL_SECONDS:
        return _cache[1]
    try:
        return await read_overrides(db)
    except Exception:
        logger.exception("Notification template read failed; using defaults")
        return _EMPTY


async def resolve_locale(db: Prisma, user_id: str | None) -> str:
    """The locale of the user's most recently seen device, else English."""
    if not user_id:
        return DEFAULT_LOCALE
    try:
        device = await db.devicetoken.find_first(
            where={"userId": user_id}, order={"lastSeenAt": "desc"}
        )
    except Exception:
        logger.exception("Locale lookup failed; using %s", DEFAULT_LOCALE)
        return DEFAULT_LOCALE
    return normalize_locale(getattr(device, "locale", None))


@dataclass(frozen=True)
class Rendered:
    title: str
    body: str
    push_enabled: bool


async def render_notification(
    db: Prisma,
    type_: NotificationType | str,
    audience: Audience | str,
    values: Mapping[str, object],
    user_id: str | None,
) -> Rendered:
    """The final title and body for one recipient, and whether to push it."""
    definition = DEFAULT_TEMPLATES[(NotificationType(type_), Audience(audience))]
    overrides = await load_overrides(db)
    locale = await resolve_locale(db, user_id)
    title, body = overrides.resolve(definition, locale)
    # An override made only of optional fragments can come out empty; never
    # send a blank title or body.
    return Rendered(
        title=render_template(title, values, definition.names)
        or render_template(definition.title, values, definition.names),
        body=render_template(body, values, definition.names)
        or render_template(definition.body, values, definition.names),
        push_enabled=overrides.push_enabled(definition),
    )


# ── Admin writes ───────────────────────────────────────────────────────────


async def save_override(
    db: Prisma,
    definition: TemplateDef,
    locale: str,
    *,
    title: str,
    body: str,
    admin_id: str,
) -> None:
    now = datetime.now(timezone.utc)
    key = {
        "type": str(definition.type),
        "audience": str(definition.audience),
        "locale": locale,
    }
    fields = {"title": title, "body": body, "updatedById": admin_id, "updatedAt": now}
    await db.notificationtemplate.upsert(
        where={"type_audience_locale": key},
        data={"create": {**key, **fields}, "update": fields},
    )
    invalidate_cache()


async def delete_override(db: Prisma, definition: TemplateDef, locale: str) -> None:
    await db.notificationtemplate.delete_many(
        where={
            "type": str(definition.type),
            "audience": str(definition.audience),
            "locale": locale,
        }
    )
    invalidate_cache()


async def set_push_enabled(
    db: Prisma, definition: TemplateDef, enabled: bool
) -> None:
    key = {"type": str(definition.type), "audience": str(definition.audience)}
    fields = {"pushEnabled": enabled, "updatedAt": datetime.now(timezone.utc)}
    await db.notificationtypesetting.upsert(
        where={"type_audience": key},
        data={"create": {**key, **fields}, "update": fields},
    )
    invalidate_cache()


# ── Admin view ─────────────────────────────────────────────────────────────


def describe_template(
    definition: TemplateDef, overrides: Overrides
) -> NotificationTemplateResponse:
    """The admin's picture of one template: default, per-locale text, switch."""
    key = (str(definition.type), str(definition.audience))
    locales: dict[str, LocaleCopyResponse | None] = {}
    for locale in LOCALES:
        override = overrides.templates.get((*key, locale))
        if override:
            locales[locale] = LocaleCopyResponse(
                title=override.title,
                body=override.body,
                isOverride=True,
                updatedAt=override.updated_at,
            )
        elif locale == DEFAULT_LOCALE:
            locales[locale] = LocaleCopyResponse(
                title=definition.title, body=definition.body, isOverride=False
            )
        else:
            locales[locale] = None
    return NotificationTemplateResponse(
        type=key[0],
        audience=key[1],
        category=definition.category.value,
        description=definition.description,
        pushEnabled=overrides.push_enabled(definition),
        placeholders=[
            PlaceholderResponse(name=p.name, example=p.example)
            for p in definition.placeholders
        ],
        default=DefaultCopyResponse(title=definition.title, body=definition.body),
        locales=locales,
    )
