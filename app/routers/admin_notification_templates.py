from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from prisma import Prisma

from app import get_admin_user, get_db
from app.services.device_tokens import SUPPORTED_LOCALES
from app.models.notification_template import (
    NotificationCopy,
    NotificationPreviewResponse,
    NotificationPushSwitch,
    NotificationTemplateListResponse,
    NotificationTemplateResponse,
)
from app.services.activity_log import log_admin_activity
from app.services.notification_template_store import (
    delete_override,
    describe_template,
    read_overrides,
    save_override,
    set_push_enabled,
)
from app.services.notification_templates import (
    DEFAULT_TEMPLATES,
    TemplateDef,
    find_stray_braces,
    render_template,
    validate_placeholders,
)

router = APIRouter(
    prefix="/admin/notification-templates", tags=["Notification Templates"]
)

Locale = Literal[tuple(sorted(SUPPORTED_LOCALES))]

# The activity log keeps what was saved so an edit can be reviewed or reverted.
LOGGED_TEXT_LIMIT = 200


def _definition(template_type: str, audience: str) -> TemplateDef:
    definition = DEFAULT_TEMPLATES.get((template_type, audience))
    if definition is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Unknown notification template",
        )
    return definition


def _check_placeholders(definition: TemplateDef, copy: NotificationCopy) -> None:
    unknown = list(
        dict.fromkeys(
            validate_placeholders(copy.title, definition.names)
            + validate_placeholders(copy.body, definition.names)
        )
    )
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": "Unknown placeholders: "
                + ", ".join("{%s}" % name for name in unknown),
                "unknownPlaceholders": unknown,
            },
        )
    stray = find_stray_braces(copy.title) + find_stray_braces(copy.body)
    if stray:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "message": "Malformed placeholders: "
                + ", ".join(fragment[:40] for fragment in stray),
                "unknownPlaceholders": [],
            },
        )


async def _current(db: Prisma, definition: TemplateDef) -> NotificationTemplateResponse:
    return describe_template(definition, await read_overrides(db))


def _target_id(definition: TemplateDef, *parts: str) -> str:
    return ":".join([str(definition.type), str(definition.audience), *parts])


@router.get("", response_model=NotificationTemplateListResponse)
async def list_templates(
    _=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    overrides = await read_overrides(db)
    return NotificationTemplateListResponse(
        templates=[
            describe_template(definition, overrides)
            for definition in DEFAULT_TEMPLATES.values()
        ]
    )


@router.put(
    "/{template_type}/{audience}/{locale}", response_model=NotificationTemplateResponse
)
async def save_template(
    template_type: str,
    audience: str,
    locale: Locale,
    payload: NotificationCopy,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    definition = _definition(template_type, audience)
    _check_placeholders(definition, payload)
    await save_override(
        db,
        definition,
        locale,
        title=payload.title,
        body=payload.body,
        admin_id=admin.id,
    )
    await log_admin_activity(
        db,
        admin.id,
        "UPDATE_NOTIFICATION_TEMPLATE",
        "NotificationTemplate",
        _target_id(definition, locale),
        {
            "name": "{} ({}, {})".format(template_type, audience, locale),
            "title": payload.title[:LOGGED_TEXT_LIMIT],
            "body": payload.body[:LOGGED_TEXT_LIMIT],
        },
    )
    return await _current(db, definition)


@router.delete(
    "/{template_type}/{audience}/{locale}", status_code=status.HTTP_204_NO_CONTENT
)
async def reset_template(
    template_type: str,
    audience: str,
    locale: Locale,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    definition = _definition(template_type, audience)
    await delete_override(db, definition, locale)
    await log_admin_activity(
        db,
        admin.id,
        "RESET_NOTIFICATION_TEMPLATE",
        "NotificationTemplate",
        _target_id(definition, locale),
        {"name": "{} ({}, {})".format(template_type, audience, locale)},
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/{template_type}/{audience}", response_model=NotificationTemplateResponse)
async def switch_push(
    template_type: str,
    audience: str,
    payload: NotificationPushSwitch,
    admin=Depends(get_admin_user),
    db: Prisma = Depends(get_db),
):
    definition = _definition(template_type, audience)
    await set_push_enabled(db, definition, payload.pushEnabled)
    await log_admin_activity(
        db,
        admin.id,
        "UPDATE_NOTIFICATION_PUSH",
        "NotificationTemplate",
        _target_id(definition),
        {
            "name": "{} ({})".format(template_type, audience),
            "status": "push on" if payload.pushEnabled else "push off",
        },
    )
    return await _current(db, definition)


@router.post(
    "/{template_type}/{audience}/{locale}/preview",
    response_model=NotificationPreviewResponse,
)
async def preview_template(
    template_type: str,
    audience: str,
    locale: Locale,
    payload: NotificationCopy,
    _=Depends(get_admin_user),
):
    definition = _definition(template_type, audience)
    _check_placeholders(definition, payload)
    examples = {p.name: p.example for p in definition.placeholders}
    return NotificationPreviewResponse(
        title=render_template(payload.title, examples, definition.names),
        body=render_template(payload.body, examples, definition.names),
    )
