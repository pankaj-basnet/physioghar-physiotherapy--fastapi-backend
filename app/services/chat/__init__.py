"""Real-time chat: 1:1 and group conversations, receipts, attachments, push.

See docs/chat.md for the protocol and operations notes.
"""

from app.services.chat.errors import ChatError
from app.services.chat.realtime import realtime

__all__ = ["ChatError", "realtime"]
