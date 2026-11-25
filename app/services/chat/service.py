"""Chat business logic and Prisma queries. No HTTP or WebSocket awareness.

Sending a message, in one transaction:
  1. bump the conversation's ``lastSeq`` with ``UPDATE … RETURNING`` (a row lock,
     so two concurrent sends get consecutive seqs and never the same one);
  2. insert the message with that seq, text encrypted;
  3. mark it delivered to and read by the sender.
A retried send with the same ``clientMsgId`` returns the stored row and is
never saved twice (unique ``senderId + clientMsgId``).

Membership is checked on every call. A non-member gets ``NotFound``, never
``Forbidden``, so conversation ids reveal nothing.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from prisma import Prisma
from prisma.errors import UniqueViolationError

from app.config import settings
from app.services.chat import crypto
from app.services.chat.errors import (
    BadRequest,
    ChatUnavailable,
    Forbidden,
    NotFound,
    PayloadTooLarge,
)
from app.services.chat.policy import check_direct, check_group_creator
from app.upload_utils import EXTENSION_TO_MIME, check_magic_bytes

logger = logging.getLogger(__name__)

MAX_BODY = 4000
MAX_TITLE = 100
MAX_GROUP_MEMBERS = 50
DEFAULT_PAGE = 50
MAX_PAGE = 200
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
# Upload/Chat/{conversationId}/{random}.bin
CHAT_ROOT = Path(settings.upload_dir).resolve() / "Chat"
ATTACHMENT_ROUTE = "/api/v1/chat/attachments/{id}/file"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def require_chat_enabled() -> None:
    if not crypto.is_configured():
        raise ChatUnavailable("Chat is not available right now")


def _enum(value) -> str:
    return str(getattr(value, "value", value))


# ---------------------------------------------------------------------------
# Serialisation (decrypts; everything leaving this module is plaintext)
# ---------------------------------------------------------------------------


def _decrypt_or_placeholder(value: str | None, context: str) -> str | None:
    if value is None:
        return None
    try:
        return crypto.decrypt_text(value, context)
    except crypto.DecryptionFailed:
        logger.error("chat value could not be decrypted", extra={"context": context})
        return "[This message could not be decrypted]"


def _sign(attachment_id: str, exp: int) -> str:
    mac = hmac.new(
        settings.secret_key.encode(),
        f"chat-attachment:{attachment_id}:{exp}".encode(),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode()[:43]


def attachment_url(attachment_id: str, *, now: float | None = None) -> str:
    """A link valid for CHAT_ATTACHMENT_URL_TTL_HOURS. The expiry is rounded up
    to the hour, so the URL stays the same for an hour and images cache."""
    now = time.time() if now is None else now
    exp = (int(now) // 3600 + 1) * 3600 + settings.chat_attachment_url_ttl_hours * 3600
    return (
        ATTACHMENT_ROUTE.format(id=attachment_id)
        + f"?exp={exp}&sig={_sign(attachment_id, exp)}"
    )


def verify_attachment_signature(attachment_id: str, exp: int, sig: str) -> bool:
    if exp < time.time():
        return False
    return hmac.compare_digest(_sign(attachment_id, exp), sig or "")


def serialize_attachment(att) -> dict | None:
    if att is None:
        return None
    return {
        "id": att.id,
        "fileName": _decrypt_or_placeholder(att.fileName, crypto.file_context(att.id)),
        "mimeType": att.mimeType,
        "size": att.size,
        "url": attachment_url(att.id),
    }


def serialize_message(msg, attachment=None) -> dict:
    deleted = msg.deletedAt is not None
    return {
        "id": msg.id,
        "conversationId": msg.conversationId,
        "seq": msg.seq,
        "senderId": msg.senderId,
        "clientMsgId": msg.clientMsgId,
        "type": _enum(msg.type),
        "body": None
        if deleted
        else _decrypt_or_placeholder(msg.body, crypto.conversation_context(msg.conversationId)),
        "replyToId": msg.replyToId,
        "attachment": None if deleted else serialize_attachment(attachment),
        "createdAt": msg.createdAt,
        "editedAt": msg.editedAt,
        "deleted": deleted,
    }


async def _attachments_for(db: Prisma, messages) -> dict[str, object]:
    ids = [m.attachmentId for m in messages if m.attachmentId and m.deletedAt is None]
    if not ids:
        return {}
    rows = await db.chatattachment.find_many(where={"id": {"in": ids}})
    return {row.id: row for row in rows}


async def serialize_messages(db: Prisma, messages) -> list[dict]:
    atts = await _attachments_for(db, messages)
    return [serialize_message(m, atts.get(m.attachmentId)) for m in messages]


# ---------------------------------------------------------------------------
# Conversations
# ---------------------------------------------------------------------------


async def get_membership(db: Prisma, user_id: str, conversation_id: str):
    part = await db.chatparticipant.find_unique(
        where={"conversationId_userId": {"conversationId": conversation_id, "userId": user_id}}
    )
    if part is None:
        raise NotFound("Conversation not found")
    return part


async def member_ids(db: Prisma, conversation_id: str) -> list[str]:
    parts = await db.chatparticipant.find_many(where={"conversationId": conversation_id})
    return [p.userId for p in parts]


async def _serialize_conversations(db: Prisma, user_id: str, convs) -> list[dict]:
    if not convs:
        return []
    ids = [c.id for c in convs]
    parts = await db.chatparticipant.find_many(where={"conversationId": {"in": ids}})
    users = await db.user.find_many(where={"id": {"in": sorted({p.userId for p in parts})}})
    names = {u.id: u for u in users}
    with_messages = [c for c in convs if c.lastSeq > 0]
    last_rows = (
        await db.chatmessage.find_many(
            where={"OR": [{"conversationId": c.id, "seq": c.lastSeq} for c in with_messages]}
        )
        if with_messages
        else []
    )
    last_serialized = {
        m["conversationId"]: m for m in await serialize_messages(db, last_rows)
    }

    out = []
    for conv in convs:
        members = [p for p in parts if p.conversationId == conv.id]
        mine = next((p for p in members if p.userId == user_id), None)
        last_read = mine.lastReadSeq if mine else 0
        out.append(
            {
                "id": conv.id,
                "type": _enum(conv.type),
                "title": _decrypt_or_placeholder(
                    conv.title, crypto.conversation_context(conv.id)
                ),
                "createdById": conv.createdById,
                "lastSeq": conv.lastSeq,
                "lastMessageAt": conv.lastMessageAt,
                "createdAt": conv.createdAt,
                "unreadCount": max(0, conv.lastSeq - last_read),
                "muted": bool(mine.muted) if mine else False,
                "lastMessage": last_serialized.get(conv.id),
                "participants": [
                    {
                        "userId": p.userId,
                        "name": getattr(names.get(p.userId), "name", None),
                        "role": _enum(getattr(names.get(p.userId), "role", "")) or None,
                        "chatRole": _enum(p.role),
                        "lastDeliveredSeq": p.lastDeliveredSeq,
                        "lastReadSeq": p.lastReadSeq,
                    }
                    for p in sorted(members, key=lambda p: p.joinedAt)
                ],
            }
        )
    return out


async def list_conversations(db: Prisma, user, *, skip: int = 0, limit: int = 50) -> list[dict]:
    convs = await db.chatconversation.find_many(
        where={"participants": {"some": {"userId": user.id}}},
        order={"lastMessageAt": "desc"},
        skip=skip,
        take=limit,
    )
    return await _serialize_conversations(db, user.id, convs)


async def get_conversation(db: Prisma, user, conversation_id: str) -> dict:
    await get_membership(db, user.id, conversation_id)
    conv = await db.chatconversation.find_unique(where={"id": conversation_id})
    if conv is None:
        raise NotFound("Conversation not found")
    return (await _serialize_conversations(db, user.id, [conv]))[0]


def direct_key(a: str, b: str) -> str:
    low, high = sorted((a, b))
    return f"{low}:{high}"


@dataclass
class CreatedConversation:
    conversation: dict
    created: bool
    member_ids: list[str]


async def create_conversation(
    db: Prisma, creator, *, type_: str, member_ids_: list[str], title: str | None
) -> CreatedConversation:
    others = sorted(set(member_ids_) - {creator.id})
    if type_ == "DIRECT":
        if len(others) != 1:
            raise BadRequest("A direct chat needs exactly one other member")
        other = await check_direct(db, creator, others[0])
        key = direct_key(creator.id, other.id)
        existing = await db.chatconversation.find_unique(where={"directKey": key})
        if existing is None:
            try:
                async with db.tx() as tx:
                    existing = await tx.chatconversation.create(
                        data={"type": "DIRECT", "directKey": key, "createdById": creator.id}
                    )
                    for uid in (creator.id, other.id):
                        await tx.chatparticipant.create(
                            data={"conversationId": existing.id, "userId": uid}
                        )
                created = True
            except UniqueViolationError:
                # Both sides opened the chat at the same moment: use theirs.
                existing = await db.chatconversation.find_unique(where={"directKey": key})
                if existing is None:
                    raise
                created = False
        else:
            created = False
        members = [creator.id, other.id]
        return CreatedConversation(
            await get_conversation(db, creator, existing.id), created, members
        )

    if type_ != "GROUP":
        raise BadRequest("Unknown conversation type")
    check_group_creator(creator)
    clean_title = (title or "").strip()
    if not clean_title:
        raise BadRequest("A group chat needs a title")
    if len(clean_title) > MAX_TITLE:
        raise BadRequest(f"Title is longer than {MAX_TITLE} characters")
    if not others:
        raise BadRequest("A group chat needs at least one other member")
    if len(others) + 1 > MAX_GROUP_MEMBERS:
        raise BadRequest(f"A group chat can have at most {MAX_GROUP_MEMBERS} members")
    found = await db.user.find_many(where={"id": {"in": others}})
    if len(found) != len(others):
        raise NotFound("User not found")
    conv_id = uuid.uuid4().hex
    async with db.tx() as tx:
        await tx.chatconversation.create(
            data={
                "id": conv_id,
                "type": "GROUP",
                "title": crypto.encrypt_text(clean_title, crypto.conversation_context(conv_id)),
                "createdById": creator.id,
            }
        )
        await tx.chatparticipant.create(
            data={"conversationId": conv_id, "userId": creator.id, "role": "ADMIN"}
        )
        for uid in others:
            await tx.chatparticipant.create(data={"conversationId": conv_id, "userId": uid})
    return CreatedConversation(
        await get_conversation(db, creator, conv_id), True, [creator.id, *others]
    )


async def set_muted(db: Prisma, user, conversation_id: str, muted: bool) -> None:
    await get_membership(db, user.id, conversation_id)
    await db.chatparticipant.update_many(
        where={"conversationId": conversation_id, "userId": user.id},
        data={"muted": muted},
    )


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


async def list_messages(
    db: Prisma,
    user,
    conversation_id: str,
    *,
    before_seq: int | None = None,
    after_seq: int | None = None,
    limit: int = DEFAULT_PAGE,
) -> dict:
    """``afterSeq``: oldest first from that point (catch-up after reconnect).
    Otherwise the newest page, or the page before ``beforeSeq``. Always
    returned oldest → newest."""
    await get_membership(db, user.id, conversation_id)
    limit = max(1, min(limit, MAX_PAGE))
    where: dict = {"conversationId": conversation_id}
    if after_seq is not None:
        where["seq"] = {"gt": after_seq}
        rows = await db.chatmessage.find_many(where=where, order={"seq": "asc"}, take=limit + 1)
        has_more = len(rows) > limit
        rows = rows[:limit]
    else:
        if before_seq is not None:
            where["seq"] = {"lt": before_seq}
        rows = await db.chatmessage.find_many(where=where, order={"seq": "desc"}, take=limit + 1)
        has_more = len(rows) > limit
        rows = list(reversed(rows[:limit]))
    return {"messages": await serialize_messages(db, rows), "hasMore": has_more}


@dataclass
class SentMessage:
    message: dict
    created: bool
    member_ids: list[str]
    raw: object


def _validate_client_msg_id(value: str) -> str:
    value = (value or "").strip()
    if not 8 <= len(value) <= 64 or not all(c.isalnum() or c in "-_" for c in value):
        raise BadRequest("clientMsgId must be 8-64 letters, digits, '-' or '_'")
    return value


async def send_message(
    db: Prisma,
    sender,
    conversation_id: str,
    *,
    client_msg_id: str,
    type_: str = "TEXT",
    body: str | None = None,
    attachment_id: str | None = None,
    reply_to_id: str | None = None,
) -> SentMessage:
    client_msg_id = _validate_client_msg_id(client_msg_id)
    await get_membership(db, sender.id, conversation_id)

    existing = await db.chatmessage.find_unique(
        where={"senderId_clientMsgId": {"senderId": sender.id, "clientMsgId": client_msg_id}}
    )
    if existing is not None:
        if existing.conversationId != conversation_id:
            raise BadRequest("clientMsgId was already used in another conversation")
        return await _sent(db, existing, created=False)

    text = (body or "").strip() or None
    if text is not None and len(text) > MAX_BODY:
        raise BadRequest(f"Message is longer than {MAX_BODY} characters")
    if type_ == "TEXT":
        if text is None:
            raise BadRequest("A text message needs a body")
        if attachment_id:
            raise BadRequest("Send attachments as IMAGE or FILE messages")
    elif type_ in ("IMAGE", "FILE"):
        if not attachment_id:
            raise BadRequest("An image or file message needs an attachmentId")
        att = await db.chatattachment.find_unique(where={"id": attachment_id})
        if att is None or att.conversationId != conversation_id or att.uploadedById != sender.id:
            raise BadRequest("Attachment not found")
        if type_ == "IMAGE" and not att.mimeType.startswith("image/"):
            raise BadRequest("That attachment is not an image")
        used = await db.chatmessage.find_first(where={"attachmentId": attachment_id})
        if used is not None:
            raise BadRequest("That attachment was already sent")
    else:
        raise BadRequest("Unknown message type")

    if reply_to_id:
        target = await db.chatmessage.find_unique(where={"id": reply_to_id})
        if target is None or target.conversationId != conversation_id:
            raise BadRequest("The message you replied to was not found")

    context = crypto.conversation_context(conversation_id)
    try:
        async with db.tx() as tx:
            rows = await tx.query_raw(
                'UPDATE "ChatConversation" SET "lastSeq" = "lastSeq" + 1, '
                '"lastMessageAt" = CURRENT_TIMESTAMP WHERE "id" = $1 RETURNING "lastSeq"',
                conversation_id,
            )
            if not rows:
                raise NotFound("Conversation not found")
            seq = int(rows[0]["lastSeq"])
            msg = await tx.chatmessage.create(
                data={
                    "conversationId": conversation_id,
                    "seq": seq,
                    "senderId": sender.id,
                    "clientMsgId": client_msg_id,
                    "type": type_,
                    "body": crypto.encrypt_text(text, context) if text is not None else None,
                    "attachmentId": attachment_id,
                    "replyToId": reply_to_id,
                }
            )
            await _advance(tx, conversation_id, sender.id, "lastDeliveredSeq", seq)
            await _advance(tx, conversation_id, sender.id, "lastReadSeq", seq)
    except UniqueViolationError:
        # The same clientMsgId raced in on another socket; the transaction
        # rolled back (no seq consumed). Return the row that won.
        winner = await db.chatmessage.find_unique(
            where={"senderId_clientMsgId": {"senderId": sender.id, "clientMsgId": client_msg_id}}
        )
        if winner is None:
            raise
        return await _sent(db, winner, created=False)
    return await _sent(db, msg, created=True)


async def _sent(db: Prisma, msg, *, created: bool) -> SentMessage:
    serialized = (await serialize_messages(db, [msg]))[0]
    return SentMessage(serialized, created, await member_ids(db, msg.conversationId), msg)


async def _own_message(db: Prisma, user, message_id: str):
    msg = await db.chatmessage.find_unique(where={"id": message_id})
    if msg is None:
        raise NotFound("Message not found")
    await get_membership(db, user.id, msg.conversationId)
    if msg.senderId != user.id:
        raise Forbidden("You can only change your own messages")
    if msg.deletedAt is not None:
        raise BadRequest("This message was deleted")
    return msg


async def edit_message(db: Prisma, user, message_id: str, body: str) -> SentMessage:
    msg = await _own_message(db, user, message_id)
    if _enum(msg.type) != "TEXT":
        raise BadRequest("Only text messages can be edited")
    text = (body or "").strip()
    if not text:
        raise BadRequest("A text message needs a body")
    if len(text) > MAX_BODY:
        raise BadRequest(f"Message is longer than {MAX_BODY} characters")
    updated = await db.chatmessage.update(
        where={"id": msg.id},
        data={
            "body": crypto.encrypt_text(text, crypto.conversation_context(msg.conversationId)),
            "editedAt": utcnow(),
        },
    )
    return await _sent(db, updated, created=False)


async def delete_message(db: Prisma, user, message_id: str) -> SentMessage:
    """Soft delete: the row keeps its seq (no gap) but loses its text. The
    attachment file is removed from disk."""
    msg = await _own_message(db, user, message_id)
    updated = await db.chatmessage.update(
        where={"id": msg.id}, data={"body": None, "deletedAt": utcnow()}
    )
    if msg.attachmentId:
        att = await db.chatattachment.find_unique(where={"id": msg.attachmentId})
        if att is not None:
            _remove_file(att)
    return await _sent(db, updated, created=False)


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------


async def _advance(db, conversation_id: str, user_id: str, field: str, seq: int) -> bool:
    changed = await db.chatparticipant.update_many(
        where={"conversationId": conversation_id, "userId": user_id, field: {"lt": seq}},
        data={field: seq},
    )
    return bool(changed)


async def _clamp(db: Prisma, conversation_id: str, seq: int) -> int:
    conv = await db.chatconversation.find_unique(where={"id": conversation_id})
    if conv is None:
        raise NotFound("Conversation not found")
    return max(0, min(int(seq), conv.lastSeq))


@dataclass
class Receipt:
    conversation_id: str
    user_id: str
    delivered_seq: int
    read_seq: int
    delivered_changed: bool
    read_changed: bool
    member_ids: list[str]


async def mark_delivered(db: Prisma, user, conversation_id: str, seq: int) -> Receipt:
    await get_membership(db, user.id, conversation_id)
    seq = await _clamp(db, conversation_id, seq)
    changed = await _advance(db, conversation_id, user.id, "lastDeliveredSeq", seq)
    part = await get_membership(db, user.id, conversation_id)
    return Receipt(
        conversation_id, user.id, part.lastDeliveredSeq, part.lastReadSeq,
        changed, False, await member_ids(db, conversation_id),
    )


async def mark_read(db: Prisma, user, conversation_id: str, seq: int) -> Receipt:
    """Read implies delivered; delivered moves first so delivered >= read holds."""
    await get_membership(db, user.id, conversation_id)
    seq = await _clamp(db, conversation_id, seq)
    delivered = await _advance(db, conversation_id, user.id, "lastDeliveredSeq", seq)
    read = await _advance(db, conversation_id, user.id, "lastReadSeq", seq)
    part = await get_membership(db, user.id, conversation_id)
    return Receipt(
        conversation_id, user.id, part.lastDeliveredSeq, part.lastReadSeq,
        delivered, read, await member_ids(db, conversation_id),
    )


async def unread_total(db: Prisma, user) -> int:
    """Unread messages across every conversation, for a navigation badge."""
    parts = await db.chatparticipant.find_many(where={"userId": user.id})
    if not parts:
        return 0
    convs = await db.chatconversation.find_many(
        where={"id": {"in": [p.conversationId for p in parts]}}
    )
    last = {c.id: c.lastSeq for c in convs}
    return sum(max(0, last.get(p.conversationId, 0) - p.lastReadSeq) for p in parts)


# ---------------------------------------------------------------------------
# Attachments
# ---------------------------------------------------------------------------


def _storage_path(conversation_id: str, storage_key: str) -> Path:
    path = (CHAT_ROOT / conversation_id / storage_key).resolve()
    if CHAT_ROOT not in path.parents:
        raise NotFound("Attachment not found")
    return path


def _remove_file(att) -> None:
    try:
        _storage_path(att.conversationId, att.storageKey).unlink(missing_ok=True)
    except (OSError, NotFound):
        logger.warning("chat attachment file not removed", extra={"attachmentId": att.id})


def _safe_display_name(filename: str, ext: str) -> str:
    name = Path(filename or "").name.strip().replace("\x00", "")
    return (name or f"file{ext}")[:200]


async def save_attachment(
    db: Prisma, user, conversation_id: str, *, filename: str, content: bytes
) -> dict:
    await get_membership(db, user.id, conversation_id)
    max_bytes = settings.chat_max_upload_mb * 1024 * 1024
    if len(content) > max_bytes:
        raise PayloadTooLarge(f"File exceeds the {settings.chat_max_upload_mb} MB limit")
    if not content:
        raise BadRequest("The file is empty")
    ext = Path(filename or "").suffix.lower()
    if ext not in EXTENSION_TO_MIME:
        raise BadRequest("Only images, PDF and Word documents can be sent")
    if not check_magic_bytes(filename, content):
        raise BadRequest("File content does not match its type")

    attachment_id = uuid.uuid4().hex
    storage_key = f"{uuid.uuid4().hex}.bin"
    path = _storage_path(conversation_id, storage_key)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    sealed = crypto.encrypt_bytes(content, crypto.file_context(attachment_id))
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(fd, "wb") as out:
        out.write(sealed)
    try:
        att = await db.chatattachment.create(
            data={
                "id": attachment_id,
                "conversationId": conversation_id,
                "storageKey": storage_key,
                "fileName": crypto.encrypt_text(
                    _safe_display_name(filename, ext), crypto.file_context(attachment_id)
                ),
                "mimeType": EXTENSION_TO_MIME[ext],
                "size": len(content),
                "uploadedById": user.id,
            }
        )
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return serialize_attachment(att)


@dataclass
class OpenedAttachment:
    content: bytes
    file_name: str
    mime_type: str


async def open_attachment(db: Prisma, attachment_id: str) -> OpenedAttachment:
    att = await db.chatattachment.find_unique(where={"id": attachment_id})
    if att is None:
        raise NotFound("Attachment not found")
    msg = await db.chatmessage.find_first(where={"attachmentId": attachment_id})
    if msg is not None and msg.deletedAt is not None:
        raise NotFound("Attachment not found")
    path = _storage_path(att.conversationId, att.storageKey)
    try:
        blob = path.read_bytes()
    except FileNotFoundError:
        raise NotFound("Attachment not found") from None
    context = crypto.file_context(att.id)
    return OpenedAttachment(
        content=crypto.decrypt_bytes(blob, context),
        file_name=crypto.decrypt_text(att.fileName, context),
        mime_type=att.mimeType,
    )
