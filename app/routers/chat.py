"""Chat: REST for history, uploads and receipts; one WebSocket per device for live events.

Protocol and examples: docs/chat.md. Business logic lives in app/services/chat/.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque
from urllib.parse import quote

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from prisma import Prisma

from app.config import settings
from app.database import get_db
from app.deps import get_current_user
from app.models.chat import (
    ChatAttachmentResponse,
    ChatContactResponse,
    ChatConversationCreate,
    ChatConversationResponse,
    ChatDeliveredResponse,
    ChatMessageCreate,
    ChatMessageEdit,
    ChatMessagePage,
    ChatMessageResponse,
    ChatReadResponse,
    ChatSeqRequest,
    ChatTicketResponse,
    ChatUnreadResponse,
)
from app.services.chat import crypto, events, policy, service
from app.services.chat.auth import Unauthorized, authenticate_token, issue_ticket
from app.services.chat.errors import BadRequest, ChatError, Forbidden, RateLimited
from app.services.chat.realtime import Connection, event, realtime

logger = logging.getLogger(__name__)


def _chat_enabled() -> None:
    try:
        service.require_chat_enabled()
    except ChatError as exc:
        raise _http(exc) from None


router = APIRouter(prefix="/chat", tags=["Chat"])
# Everything except the signed file link and the socket (which authenticate
# themselves) needs a logged-in, approved user and configured encryption keys.
api = APIRouter(dependencies=[Depends(_chat_enabled)])


def _http(exc: ChatError) -> HTTPException:
    return HTTPException(
        status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}
    )


async def _run(coro):
    try:
        return await coro
    except ChatError as exc:
        raise _http(exc) from None


# ---------------------------------------------------------------------------
# REST
# ---------------------------------------------------------------------------


@api.get("/conversations", response_model=list[ChatConversationResponse])
async def list_conversations(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    return await _run(service.list_conversations(db, current_user, skip=skip, limit=limit))


@api.post("/conversations", response_model=ChatConversationResponse)
async def create_conversation(
    data: ChatConversationCreate,
    response: Response,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """201 for a new conversation; 200 when the direct chat already existed."""
    members = list(data.memberIds)
    if data.therapistId:
        members.append(await _run(policy.therapist_user_id(db, data.therapistId)))
    created = await _run(
        service.create_conversation(
            db, current_user, type_=data.type, member_ids_=members, title=data.title
        )
    )
    response.status_code = status.HTTP_201_CREATED if created.created else status.HTTP_200_OK
    await events.announce_conversation(created, current_user.id)
    return created.conversation


@api.post("/ws-ticket", response_model=ChatTicketResponse)
async def ws_ticket(current_user=Depends(get_current_user)):
    """A 60-second token that only opens a chat socket. For clients (the web
    app) that must not hand their access token to browser JavaScript."""
    return issue_ticket(current_user)


@api.get("/contacts", response_model=list[ChatContactResponse])
async def list_contacts(current_user=Depends(get_current_user), db: Prisma = Depends(get_db)):
    """Who the caller may open a chat with: a therapist's own patients, or the
    therapists a patient has booked."""
    return await policy.contacts(db, current_user)


@api.get("/unread", response_model=ChatUnreadResponse)
async def unread_count(current_user=Depends(get_current_user), db: Prisma = Depends(get_db)):
    return {"unread": await service.unread_total(db, current_user)}


@api.get("/conversations/{conversation_id}", response_model=ChatConversationResponse)
async def get_conversation(
    conversation_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    return await _run(service.get_conversation(db, current_user, conversation_id))


@api.put("/conversations/{conversation_id}/mute", status_code=status.HTTP_204_NO_CONTENT)
async def mute_conversation(
    conversation_id: str,
    muted: bool = Query(True),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    await _run(service.set_muted(db, current_user, conversation_id, muted))


@api.get("/conversations/{conversation_id}/messages", response_model=ChatMessagePage)
async def list_messages(
    conversation_id: str,
    beforeSeq: int | None = Query(None, ge=1),
    afterSeq: int | None = Query(None, ge=0),
    limit: int = Query(service.DEFAULT_PAGE, ge=1, le=service.MAX_PAGE),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    return await _run(
        service.list_messages(
            db, current_user, conversation_id,
            before_seq=beforeSeq, after_seq=afterSeq, limit=limit,
        )
    )


@api.post(
    "/conversations/{conversation_id}/messages",
    response_model=ChatMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
async def send_message(
    conversation_id: str,
    data: ChatMessageCreate,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """REST fallback; the apps normally send over the socket."""
    sent = await _run(
        service.send_message(
            db, current_user, conversation_id,
            client_msg_id=data.clientMsgId, type_=data.type, body=data.body,
            attachment_id=data.attachmentId, reply_to_id=data.replyToId,
        )
    )
    await events.announce_message(db, current_user, sent)
    return sent.message


@api.post("/conversations/{conversation_id}/delivered", response_model=ChatDeliveredResponse)
async def mark_delivered(
    conversation_id: str,
    data: ChatSeqRequest,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    receipt = await _run(service.mark_delivered(db, current_user, conversation_id, data.seq))
    await events.announce_receipt(receipt)
    return {"lastDeliveredSeq": receipt.delivered_seq}


@api.post("/conversations/{conversation_id}/read", response_model=ChatReadResponse)
async def mark_read(
    conversation_id: str,
    data: ChatSeqRequest,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    receipt = await _run(service.mark_read(db, current_user, conversation_id, data.seq))
    await events.announce_receipt(receipt)
    return {"lastDeliveredSeq": receipt.delivered_seq, "lastReadSeq": receipt.read_seq}


@api.post(
    "/conversations/{conversation_id}/attachments",
    response_model=ChatAttachmentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_attachment(
    conversation_id: str,
    file: UploadFile = File(...),
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    """Upload first, then send an IMAGE/FILE message with the returned id."""
    limit = settings.chat_max_upload_mb * 1024 * 1024
    content = await file.read(limit + 1)
    return await _run(
        service.save_attachment(
            db, current_user, conversation_id,
            filename=file.filename or "", content=content,
        )
    )


@api.patch("/messages/{message_id}", response_model=ChatMessageResponse)
async def edit_message(
    message_id: str,
    data: ChatMessageEdit,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    sent = await _run(service.edit_message(db, current_user, message_id, data.body))
    await events.announce_change(sent, "message.updated")
    return sent.message


@api.delete("/messages/{message_id}", response_model=ChatMessageResponse)
async def delete_message(
    message_id: str,
    current_user=Depends(get_current_user),
    db: Prisma = Depends(get_db),
):
    sent = await _run(service.delete_message(db, current_user, message_id))
    await events.announce_change(sent, "message.deleted")
    return sent.message


@router.get("/attachments/{attachment_id}/file")
async def download_attachment(
    attachment_id: str,
    exp: int = Query(...),
    sig: str = Query(..., max_length=64),
    db: Prisma = Depends(get_db),
):
    """No auth header: the signed link from the message is the credential, so
    <img src> works. Links expire (CHAT_ATTACHMENT_URL_TTL_HOURS)."""
    _chat_enabled()
    if not service.verify_attachment_signature(attachment_id, exp, sig):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")
    opened = await _run(service.open_attachment(db, attachment_id))
    inline = opened.mime_type.startswith("image/") or opened.mime_type == "application/pdf"
    disposition = "inline" if inline else "attachment"
    return Response(
        content=opened.content,
        media_type=opened.mime_type if inline else "application/octet-stream",
        headers={
            "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(opened.file_name)}",
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600",
        },
    )


router.include_router(api)


# ---------------------------------------------------------------------------
# WebSocket
# ---------------------------------------------------------------------------

AUTH_TIMEOUT_SECONDS = 10
MAX_FRAME_BYTES = 16 * 1024
# Per connection: at most this many sends (and typing frames) in the window.
SEND_LIMIT, SEND_WINDOW_SECONDS = 30, 30.0
TYPING_LIMIT, TYPING_WINDOW_SECONDS = 20, 30.0
CLOSE_UNAUTHORIZED, CLOSE_FORBIDDEN, CLOSE_TRY_LATER = 4401, 4403, 1013


class _Window:
    """Sliding-window counter for one connection."""

    def __init__(self, limit: int, seconds: float):
        self.limit, self.seconds = limit, seconds
        self.hits: deque[float] = deque()

    def allow(self) -> bool:
        now = time.monotonic()
        while self.hits and now - self.hits[0] > self.seconds:
            self.hits.popleft()
        if len(self.hits) >= self.limit:
            return False
        self.hits.append(now)
        return True


def _error(code: str, message: str, ref: str | None = None) -> dict:
    data = {"code": code, "message": message}
    if ref:
        data["ref"] = ref
    return event("error", data)


def _require(data: dict, key: str):
    value = data.get(key)
    if value in (None, ""):
        raise BadRequest(f"{key} is required")
    return value


def _int(data: dict, key: str) -> int:
    value = _require(data, key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise BadRequest(f"{key} must be a non-negative integer")
    return value


class _Session:
    def __init__(self, ws: WebSocket, db: Prisma, user):
        self.ws, self.db, self.user = ws, db, user
        self.conn = Connection(user.id, ws)
        self.sends = _Window(SEND_LIMIT, SEND_WINDOW_SECONDS)
        self.typing = _Window(TYPING_LIMIT, TYPING_WINDOW_SECONDS)
        self.members_of: dict[str, list[str]] = {}

    async def handle(self, frame: dict) -> None:
        type_ = frame.get("type")
        data = frame.get("data") or {}
        if not isinstance(data, dict):
            raise BadRequest("data must be an object")
        if type_ == "ping":
            await realtime.touch(self.conn)
            await self.conn.send(event("pong", {}))
        elif type_ == "message.send":
            await self._send(data)
        elif type_ == "message.delivered":
            receipt = await service.mark_delivered(
                self.db, self.user, _require(data, "conversationId"), _int(data, "seq")
            )
            await events.announce_receipt(receipt)
        elif type_ == "message.read":
            receipt = await service.mark_read(
                self.db, self.user, _require(data, "conversationId"), _int(data, "seq")
            )
            await events.announce_receipt(receipt)
        elif type_ == "typing":
            await self._typing(data)
        else:
            raise BadRequest(f"Unknown frame type: {type_!r}")

    async def _send(self, data: dict) -> None:
        ref = data.get("clientMsgId")
        try:
            if not self.sends.allow():
                raise RateLimited("You're sending messages too fast")
            sent = await service.send_message(
                self.db, self.user, _require(data, "conversationId"),
                client_msg_id=_require(data, "clientMsgId"),
                type_=data.get("type") or "TEXT",
                body=data.get("body"),
                attachment_id=data.get("attachmentId"),
                reply_to_id=data.get("replyToId"),
            )
        except ChatError as exc:
            await self.conn.send(_error(exc.code, exc.message, ref))
            return
        await self.conn.send(event("message.ack", {"clientMsgId": ref, "message": sent.message}))
        await events.announce_message(self.db, self.user, sent, origin=self.conn)

    async def _typing(self, data: dict) -> None:
        if not self.typing.allow():
            return  # silently drop: typing is best effort
        conversation_id = _require(data, "conversationId")
        members = self.members_of.get(conversation_id)
        if members is None:
            await service.get_membership(self.db, self.user.id, conversation_id)
            members = await service.member_ids(self.db, conversation_id)
            self.members_of[conversation_id] = members
        others = [uid for uid in members if uid != self.user.id]
        await realtime.publish(
            others, event("typing", {"conversationId": conversation_id, "userId": self.user.id})
        )


async def _receive_frame(ws: WebSocket) -> dict | None:
    """The next JSON frame; None when the client disconnected."""
    message = await ws.receive()
    if message["type"] == "websocket.disconnect":
        return None
    text = message.get("text")
    if text is None:
        raise BadRequest("Frames must be JSON text")
    if len(text.encode()) > MAX_FRAME_BYTES:
        raise BadRequest("Frame too large")
    try:
        frame = json.loads(text)
    except ValueError:
        raise BadRequest("Frames must be JSON") from None
    if not isinstance(frame, dict):
        raise BadRequest("Frames must be JSON objects")
    return frame


@router.websocket("/ws")
async def chat_socket(ws: WebSocket, db: Prisma = Depends(get_db)):
    """First frame within 10 s: {"type":"auth","data":{"token":"<access token>"}}.
    The token never goes in the URL, so it stays out of proxy and access logs."""
    await ws.accept()
    if not crypto.is_configured():
        await ws.send_json(_error("chat_unavailable", "Chat is not available right now"))
        await ws.close(code=CLOSE_TRY_LATER)
        return

    try:
        first = await asyncio.wait_for(_receive_frame(ws), AUTH_TIMEOUT_SECONDS)
        if first is None:
            return
        if first.get("type") != "auth":
            raise Unauthorized("Authenticate first")
        user = await authenticate_token(db, (first.get("data") or {}).get("token"))
    except (asyncio.TimeoutError, BadRequest, Unauthorized) as exc:
        message = getattr(exc, "message", "Authentication timed out")
        await ws.send_json(_error("unauthorized", message))
        await ws.close(code=CLOSE_UNAUTHORIZED)
        return
    except Forbidden as exc:
        await ws.send_json(_error(exc.code, exc.message))
        await ws.close(code=CLOSE_FORBIDDEN)
        return
    except WebSocketDisconnect:
        return

    session = _Session(ws, db, user)
    await realtime.register(session.conn)
    try:
        await session.conn.send(event("auth.ok", {"userId": user.id}))
        while True:
            try:
                frame = await _receive_frame(ws)
            except BadRequest as exc:
                await session.conn.send(_error(exc.code, exc.message))
                continue
            if frame is None:
                break
            try:
                await session.handle(frame)
            except ChatError as exc:
                await session.conn.send(_error(exc.code, exc.message))
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("chat socket failed", extra={"userId": user.id})
    finally:
        await realtime.unregister(session.conn)
