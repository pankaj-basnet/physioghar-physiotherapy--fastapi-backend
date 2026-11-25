"""Announce chat changes to members' open sockets (and push when they have none).

Used by both the REST routes and the WebSocket, so a message sent over either
reaches everyone the same way.
"""

from __future__ import annotations

from prisma import Prisma

from app.services.chat.push import schedule_chat_push
from app.services.chat.realtime import Connection, event, realtime
from app.services.chat.service import CreatedConversation, Receipt, SentMessage


async def announce_message(
    db: Prisma, sender, sent: SentMessage, *, origin: Connection | None = None
) -> None:
    """``message.new`` to every member's sockets except the one that sent it
    (that one gets ``message.ack``), then a push to members who are offline.
    A replayed send (``created`` false) is not announced again."""
    if not sent.created:
        return
    await realtime.publish(sent.member_ids, event("message.new", sent.message), exclude=origin)
    schedule_chat_push(db, sender, sent.message, sent.member_ids)


async def announce_change(sent: SentMessage, type_: str) -> None:
    await realtime.publish(sent.member_ids, event(type_, sent.message))


async def announce_conversation(created: CreatedConversation, creator_id: str) -> None:
    if not created.created:
        return
    others = [uid for uid in created.member_ids if uid != creator_id]
    await realtime.publish(
        others, event("conversation.new", {"conversationId": created.conversation["id"]})
    )


async def announce_receipt(receipt: Receipt) -> None:
    others = [uid for uid in receipt.member_ids if uid != receipt.user_id]
    if receipt.delivered_changed and not receipt.read_changed:
        await realtime.publish(
            others,
            event(
                "message.delivered",
                {
                    "conversationId": receipt.conversation_id,
                    "userId": receipt.user_id,
                    "seq": receipt.delivered_seq,
                },
            ),
        )
    if receipt.read_changed:
        await realtime.publish(
            others,
            event(
                "message.read",
                {
                    "conversationId": receipt.conversation_id,
                    "userId": receipt.user_id,
                    "seq": receipt.read_seq,
                },
            ),
        )
