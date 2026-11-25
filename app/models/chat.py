from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, model_validator

ConversationType = Literal["DIRECT", "GROUP"]
MessageType = Literal["TEXT", "IMAGE", "FILE"]


class ChatConversationCreate(BaseModel):
    """Open (or reuse) a chat. Name the other person by user id in `memberIds`,
    or — from a booking, which only carries the therapist profile id — by
    `therapistId`."""

    type: ConversationType = "DIRECT"
    memberIds: list[str] = Field(default_factory=list, max_length=50)
    therapistId: str | None = None
    title: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def _someone(self) -> "ChatConversationCreate":
        if not self.memberIds and not self.therapistId:
            raise ValueError("memberIds or therapistId is required")
        return self


class ChatContactResponse(BaseModel):
    userId: str
    name: str | None
    role: str
    therapistId: str | None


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


class ChatTicketResponse(BaseModel):
    ticket: str
    expiresIn: int
