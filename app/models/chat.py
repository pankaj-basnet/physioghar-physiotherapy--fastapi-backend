from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

ConversationType = Literal["DIRECT", "GROUP"]
MessageType = Literal["TEXT", "IMAGE", "FILE"]


class ChatConversationCreate(BaseModel):
    type: ConversationType = "DIRECT"
    memberIds: list[str] = Field(min_length=1, max_length=50)
    title: str | None = Field(default=None, max_length=100)


class ChatMessageCreate(BaseModel):
    clientMsgId: str = Field(min_length=8, max_length=64)
    type: MessageType = "TEXT"
    body: str | None = Field(default=None, max_length=4000)
    attachmentId: str | None = None
    replyToId: str | None = None


class ChatMessageEdit(BaseModel):
    body: str = Field(min_length=1, max_length=4000)


class ChatSeqRequest(BaseModel):
    seq: int = Field(ge=0)


class ChatAttachmentResponse(BaseModel):
    id: str
    fileName: str | None
    mimeType: str
    size: int
    url: str


class ChatMessageResponse(BaseModel):
    id: str
    conversationId: str
    seq: int
    senderId: str | None
    clientMsgId: str
    type: str
    body: str | None
    replyToId: str | None
    attachment: ChatAttachmentResponse | None
    createdAt: datetime
    editedAt: datetime | None
    deleted: bool


class ChatParticipantResponse(BaseModel):
    userId: str
    name: str | None
    role: str | None
    chatRole: str
    lastDeliveredSeq: int
    lastReadSeq: int


class ChatConversationResponse(BaseModel):
    id: str
    type: str
    title: str | None
    createdById: str | None
    lastSeq: int
    lastMessageAt: datetime
    createdAt: datetime
    unreadCount: int
    muted: bool
    lastMessage: ChatMessageResponse | None
    participants: list[ChatParticipantResponse]


class ChatMessagePage(BaseModel):
    messages: list[ChatMessageResponse]
    hasMore: bool


class ChatDeliveredResponse(BaseModel):
    lastDeliveredSeq: int


class ChatReadResponse(BaseModel):
    lastDeliveredSeq: int
    lastReadSeq: int


class ChatUnreadResponse(BaseModel):
    unread: int
