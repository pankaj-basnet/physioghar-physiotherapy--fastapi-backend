"""Push a new chat message to members with no open socket.

Chat pushes do not go through the notification feed: a conversation is its own
inbox, and a feed row per message would bury everything else. They reuse the
same device registry and FCM provider. Skipped for the sender, for members who
muted the conversation, for admins (no app) and for anyone with an open socket
on any server (they get the message live).

Like every push, nothing here may fail the send: ``schedule_chat_push`` runs in
the background and swallows errors.
"""

from __future__ import annotations

import asyncio
import logging

from prisma import Prisma

from app.config import settings
from app.services.device_tokens import list_user_devices
from app.services.push import get_push_provider
from app.services.push.base import PushMessage, PushStatus, token_hint
from app.services.chat.realtime import realtime

logger = logging.getLogger(__name__)

CHANNEL_ID = "chat"
PUSH_TYPE = "chat.message"
PUSH_ROLES = {"PATIENT", "THERAPIST"}
PREVIEW_CHARS = 120
SEND_TIMEOUT_SECONDS = 10.0

_pending: set[asyncio.Task] = set()


def _preview(message: dict) -> str:
    if not settings.chat_push_show_preview or message.get("deleted"):
        return "New message"
    body = (message.get("body") or "").strip()
    if body:
        return body if len(body) <= PREVIEW_CHARS else body[: PREVIEW_CHARS - 1] + "…"
    return {"IMAGE": "📷 Photo", "FILE": "📎 File"}.get(message.get("type", ""), "New message")


async def push_chat_message(db: Prisma, sender, message: dict, member_ids: list[str]) -> None:
    try:
        recipients = [uid for uid in member_ids if uid != sender.id]
        if not recipients:
            return
        online = await realtime.online_users(recipients)
        offline = [uid for uid in recipients if uid not in online]
        if not offline:
            return
        parts = await db.chatparticipant.find_many(
            where={"conversationId": message["conversationId"], "userId": {"in": offline}}
        )
        unmuted = [p.userId for p in parts if not p.muted]
        if not unmuted:
            return
        users = await db.user.find_many(where={"id": {"in": unmuted}})
        targets = [u.id for u in users if str(getattr(u.role, "value", u.role)) in PUSH_ROLES]
        conv = await db.chatconversation.find_unique(where={"id": message["conversationId"]})
        title = sender.name or "New message"
        if conv is not None and str(getattr(conv.type, "value", conv.type)) == "GROUP":
            from app.services.chat.crypto import conversation_context, decrypt_text

            try:
                title = f"{sender.name} · {decrypt_text(conv.title, conversation_context(conv.id))}"
            except Exception:
                pass
        push = PushMessage(
            title=title,
            body=_preview(message),
            data={
                "type": PUSH_TYPE,
                "conversationId": message["conversationId"],
                "messageId": message["id"],
                "seq": str(message["seq"]),
                "senderId": sender.id,
            },
            channel_id=CHANNEL_ID,
        )
        provider = get_push_provider()
        for uid in targets:
            for device in await list_user_devices(db, uid):
                try:
                    result = await asyncio.wait_for(
                        provider.send(device.token, push), SEND_TIMEOUT_SECONDS
                    )
                    if result.status is PushStatus.INVALID_TOKEN:
                        await db.devicetoken.delete_many(where={"id": device.id})
                except Exception:
                    logger.exception("chat push failed for %s", token_hint(device.token))
    except Exception:
        logger.exception("chat push dispatch failed", extra={"messageId": message.get("id")})


def schedule_chat_push(db: Prisma, sender, message: dict, member_ids: list[str]) -> None:
    coroutine = push_chat_message(db, sender, message, member_ids)
    try:
        task = asyncio.create_task(coroutine)
    except RuntimeError:
        coroutine.close()
        return
    _pending.add(task)
    task.add_done_callback(_pending.discard)


async def drain_chat_pushes(timeout: float = 5.0) -> None:
    if not _pending:
        return
    tasks = set(_pending)
    _, unfinished = await asyncio.wait(tasks, timeout=timeout)
    for task in unfinished:
        task.cancel()
    await asyncio.gather(*unfinished, return_exceptions=True)
