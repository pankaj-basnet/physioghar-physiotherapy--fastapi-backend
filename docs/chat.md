# Chat

Real-time 1:1 messaging between a **therapist and their own patients**: text, images and documents, typing indicator, sent / delivered / read ticks, and push for users who are
offline. Message text, group names, file names and file contents are **encrypted at rest**.

Code: `app/routers/chat.py` (HTTP + WebSocket) → `app/services/chat/` (logic) → Prisma models
`ChatConversation`, `ChatParticipant`, `ChatMessage`, `ChatAttachment`. Tests: `test/test_chat.py`.

---

## Who can chat with whom

**Only a therapist and their own patients.**

| Pair | Allowed |
|---|---|
| Patient ↔ therapist | Only when the patient has a real booking with that therapist: a session that is `SCHEDULED`, `IN_PROGRESS`, `COMPLETED`, `RESCHEDULE_REQUESTED` or `DECLINE_REQUESTED`. An unpaid hold (`PENDING_HOLD`) or a booking that was only ever cancelled doesn't count. Either side may open the chat. |
| Admins | No (they have no chat) |
| Patient ↔ patient, therapist ↔ therapist | No |
| Group chats | No (the API refuses `type: "GROUP"`) |

Rules are checked when a conversation is **created**. An existing conversation keeps its history later.
A therapist who is not `APPROVED` gets 403 on every chat route and is never offered as a contact.
`GET /contacts` lists who the caller may chat with. Edit the rules in `app/services/chat/policy.py`.

---

## Setup

1. **Generate a key**, then put it in `.env`:
   ```sh
   uv run python -m app.services.chat.crypto generate-key     # → k20261125:Base64...
   ```
   ```
   CHAT_ENCRYPTION_KEYS=k20261125:Base64...
   ```
   **Back the key up** apart from the database (password manager / vault), and use a different key per
   environment. Without it, nobody can ever read the stored messages again. If the key is missing, the
   API still starts, but every chat route answers **503** and a warning is logged at startup.
2. **Database:**
   ```sh
   uv run prisma generate
   uv run prisma migrate deploy      # production: creates tables + CHECK constraints
   uv run prisma db push             # local dev only: tables WITHOUT the CHECK constraints
   ```
   The CHECK constraints in `migrations/20261125090000_chat` (reject plaintext, `seq > 0`,
   delivered ≥ read, …) can't be expressed in `schema.prisma`, so `db push` doesn't create them. Production
   must use `migrate deploy`. If `prisma migrate dev` offers to drop them, decline.
3. **More than one API process or server?** Set `CHAT_REDIS_ENABLED=true`. It uses `REDIS_URL`. Without
   it, users connected to different processes don't see each other's messages live. They still get them
   on the next fetch, but late.

| Setting | Default | Purpose |
|---|---|---|
| `CHAT_ENCRYPTION_KEYS` | empty (chat off) | `keyId:base64key`, comma-separated, newest first |
| `CHAT_MAX_UPLOAD_MB` | 10 | attachment size limit; keep clients in sync |
| `CHAT_PUSH_SHOW_PREVIEW` | true | `false` → pushes say only "New message" |
| `CHAT_ATTACHMENT_URL_TTL_HOURS` | 24 | lifetime of signed file links |
| `CHAT_REDIS_ENABLED` | false | Redis pub/sub fan-out and presence across processes |

**Reverse proxy:** the socket lives at `/api/v1/chat/ws`. Enable WebSocket upgrade and set the idle
timeout above 60 s (clients ping every 25 s). For nginx:
```nginx
location /api/v1/chat/ws {
    proxy_pass http://api;
    proxy_http_version 1.1;
    proxy_set_header Upgrade $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 75s;
}
```

---

## Concepts

- **`seq`**: every message has a position in its conversation: 1, 2, 3… with no gaps, safe under
  concurrent sends. Use it for ordering, paging, catch-up and receipts.
- **`clientMsgId`**: the client generates one per message (UUID, 8–64 chars of `[A-Za-z0-9_-]`). Sending
  the same id again returns the stored message instead of creating a second one, so resending after a
  reconnect is always safe.
- **Receipts** are per member: `lastDeliveredSeq` (grey ✓✓) and `lastReadSeq` (blue ✓✓). They only move
  forward, and read implies delivered. The sender's own messages count as delivered and read for them.
- **Unread count** of a conversation = `lastSeq − my lastReadSeq`.

All JSON fields are camelCase like the rest of the API. Timestamps are UTC ISO-8601.

---

## REST API

Base: `/api/v1/chat`. Every route except the signed file link needs `Authorization: Bearer <access token>`.
Errors use the API's usual envelope, with a machine `code` in `detail`:

```json
{ "success": false, "message": "Conversation not found",
  "detail": { "code": "not_found", "message": "Conversation not found" }, "requestId": "…" }
```

Codes: `bad_request` (400), `forbidden` (403), `not_found` (404, which is also what non-members get),
`too_large` (413), `chat_unavailable` (503). Validation errors are the usual 422.

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET | `/conversations` | `?skip=0&limit=50` | conversations, most recent activity first |
| GET | `/contacts` | – | who you may chat with: `[{userId, name, role, therapistId}]`. A therapist gets their patients, a patient gets the therapists they booked (`therapistId` = profile id) |
| POST | `/conversations` | `{memberIds: [userId]}` or, from a booking, `{therapistId: <therapist profile id>}` | conversation. **201** new, **200** existing chat reused |
| GET | `/conversations/{id}` | – | conversation |
| PUT | `/conversations/{id}/mute` | `?muted=true\|false` | 204 (no pushes while muted) |
| GET | `/conversations/{id}/messages` | `?beforeSeq=&afterSeq=&limit=50` (max 200) | `{messages: [oldest→newest], hasMore}` |
| POST | `/conversations/{id}/messages` | `{clientMsgId, type?: "TEXT"\|"IMAGE"\|"FILE", body?, attachmentId?, replyToId?}` | message (201). REST fallback; apps normally send over the socket |
| POST | `/conversations/{id}/delivered` | `{seq}` | `{lastDeliveredSeq}` |
| POST | `/conversations/{id}/read` | `{seq}` | `{lastDeliveredSeq, lastReadSeq}` |
| POST | `/conversations/{id}/attachments` | multipart `file` | attachment (201); then send an IMAGE/FILE message with its `id` |
| PATCH | `/messages/{id}` | `{body}` | message (own TEXT messages only) |
| DELETE | `/messages/{id}` | – | message with `deleted: true` (own messages only; the file is removed) |
| GET | `/attachments/{id}/file?exp=&sig=` | – | the decrypted file. No auth header: the signed `url` is the credential |
| GET | `/unread` | – | `{unread}` across all conversations, for a nav badge |
| POST | `/ws-ticket` | – | `{ticket, expiresIn: 60}`: a token that only opens the socket (see below) |
| WS | `/ws` | see below | |

Push device registration reuses the existing `POST /api/v1/notifications/devices`.

**Paging:** no params → newest page. `beforeSeq` → the page before it (scrolling up). `afterSeq` →
everything after it, oldest first (catch-up after a reconnect; repeat while `hasMore`).

**Conversation:**
```json
{ "id": "ck…", "type": "DIRECT", "title": null, "createdById": "ck…",
  "lastSeq": 12, "lastMessageAt": "2026-11-25T05:01:29.123Z", "createdAt": "…",
  "unreadCount": 2, "muted": false,
  "lastMessage": { …message… },
  "participants": [
    { "userId": "ck…", "name": "Dr. Tara", "role": "THERAPIST", "chatRole": "MEMBER",
      "lastDeliveredSeq": 12, "lastReadSeq": 10 } ] }
```

**Message:**
```json
{ "id": "ck…", "conversationId": "ck…", "seq": 12, "senderId": "ck…", "clientMsgId": "6f1c…",
  "type": "IMAGE", "body": "caption or text", "replyToId": null,
  "attachment": { "id": "…", "fileName": "knee.png", "mimeType": "image/png", "size": 269923,
                  "url": "/api/v1/chat/attachments/…/file?exp=…&sig=…" },
  "createdAt": "…", "editedAt": null, "deleted": false }
```
`url` is relative: prefix the API base URL. It stays the same for an hour, so images cache, and it
expires after `CHAT_ATTACHMENT_URL_TTL_HOURS`. Fetch the message again to get a fresh one.

**Attachments:** JPG, PNG, GIF, WebP, PDF, DOC, DOCX, up to `CHAT_MAX_UPLOAD_MB`. The content must match
the extension (magic bytes are checked). Images and PDFs are served inline, everything else as a
download, always with `nosniff`. An attachment can be sent once, only by its uploader, and only in the
conversation it was uploaded to.

---

## WebSocket

Connect to `wss://<api>/api/v1/chat/ws`. Every frame is JSON `{"type": "...", "data": {...}}`.

**Handshake:** within 10 s send `{"type":"auth","data":{"token":"<access token or ticket>"}}`. The token
goes in the first frame, not the URL, so it stays out of access logs.

- **Mobile** sends its access token.
- **Web** keeps the access token in an httpOnly cookie, so browser JavaScript never has it. The Next.js
  server calls `POST /chat/ws-ticket` and hands the browser a **ticket**: valid for 60 seconds, accepted
  only by the socket (no REST route takes it), and subject to the same revocation and therapist-approval
  checks. Fetch a new one for every connect.

Replies:

- `{"type":"auth.ok","data":{"userId":"…"}}`
- or an `error`, then close code **4401** (bad, expired or revoked token; refresh and reconnect), **4403**
  (therapist not approved; don't retry), or **1013** (chat not configured; retry later).

**Client → server**

| type | data | When |
|---|---|---|
| `message.send` | `{conversationId, clientMsgId, type?, body?, attachmentId?, replyToId?}` | sending |
| `message.delivered` | `{conversationId, seq}` | a message arrived, or after loading/catching up |
| `message.read` | `{conversationId, seq}` | the conversation is on screen (tab visible / app in foreground) |
| `typing` | `{conversationId}` | at most every 3 s while typing |
| `ping` | `{}` | every 25 s |

**Server → client**

| type | data |
|---|---|
| `message.ack` | `{clientMsgId, message}`: your send was stored (✓) |
| `message.new` | message: from someone else, or from your other devices |
| `message.updated` / `message.deleted` | message |
| `message.delivered` | `{conversationId, userId, seq}` |
| `message.read` | `{conversationId, userId, seq}` (implies delivered) |
| `typing` | `{conversationId, userId}` |
| `conversation.new` | `{conversationId}`: your patient or therapist started a conversation with you (fetch it) |
| `pong` | `{}` |
| `error` | `{code, message, ref?}`. `ref` is the `clientMsgId` of a failed send. The socket stays open |

Limits per socket: 30 sends per 30 s (above that, `error` with code `rate_limited`), 20 typing frames per
30 s (extra ones are dropped), 16 KB per frame.

**Client rules**
- Show a new message as 🕓 straight away. Match `message.ack` / `message.new` to it by `clientMsgId`.
- On reconnect: resend every unacknowledged message. This is safe because duplicates are ignored.
- After every `auth.ok`, fetch `afterSeq=<highest seq you have>` for each open conversation, then send
  `message.delivered`.
- Reconnect with exponential backoff and jitter (1 s → 30 s). On 4401, refresh the token first.
- Close the socket when the app goes to the background. While the user has no open socket, the server
  sends pushes instead.

---

## Ticks

| Tick | Condition, for every other member |
|---|---|
| 🕓 sending | not acknowledged yet |
| ✓ sent | stored; `lastDeliveredSeq < seq` |
| grey ✓✓ delivered | `lastDeliveredSeq ≥ seq` |
| blue ✓✓ read | `lastReadSeq ≥ seq` |

In groups, a tick advances only when **all** other members have reached it.

---

## Push

Members with **no open socket** (on any server), who haven't muted the conversation, get an FCM push on
every registered device. Chat pushes don't create rows in the notification feed.

- Android channel: `chat`. The app should create it, otherwise Android uses the default channel.
- Title: the sender's name. Body: the text, `📷 Photo`, `📎 File`, or
  "New message" when `CHAT_PUSH_SHOW_PREVIEW=false`.
- `data`: `type = "chat.message"`, `conversationId`, `messageId`, `seq`, `senderId` (all strings).
- To show grey ✓✓ while the app is closed, call `POST /conversations/{conversationId}/delivered` with
  `{"seq": <seq>}` from the background message handler.

---

## Encryption at rest

AES-256-GCM. Each value uses its own key, derived with HKDF from the master key and bound to its
conversation (text) or attachment (file). Ciphertext copied anywhere else fails to decrypt. Stored as
`enc1.<keyId>.<nonce>.<ciphertext>`. Database CHECK constraints reject anything else. Details:
`app/services/chat/crypto.py`.

| Encrypted | Not encrypted (the chat needs it to work) |
|---|---|
| message text and captions, file names, file contents (and group names, if groups are ever enabled) | ids, who is in which chat, timestamps, receipts, message type, file type and size |

**Key rotation** (yearly, or after a suspected leak):
1. `CHAT_ENCRYPTION_KEYS=newId:NEWKEY,oldId:OLDKEY` (new key first), then restart.
2. `uv run scripts/chat-reencrypt.py --dry-run`, then `uv run scripts/chat-reencrypt.py`. It is safe to
   re-run.
3. When it reports "Nothing left to do", remove the old key and restart.

---

## Clients

| Client | Where | Notes |
|---|---|---|
| Web (`pv-core-web`) | `src/lib/chat/store.ts`, `src/context/chat.tsx`, `src/components/chat/ChatPage.tsx`, pages `/patient/messages` and `/therapist/messages` | All REST goes through the `src/app/api/chat/[...path]` route handler (allowlist, adds the httpOnly session token). The socket connects straight to the backend with a `/ws-ticket` ticket. Deep links: `?therapist=<profileId>`, `?user=<userId>`, `?c=<conversationId>`. CSP `connect-src` allows `wss:`. |
| Mobile (`pv-core-mobile`) | `lib/features/chat/` | Inbox at `/patient/messages` and `/therapist/messages` (alias `/messages`), conversation full screen at `/chat/:id`. Sends the access token in the first frame. Closes the socket in the background so the server pushes; push taps with `type: chat.message` open the conversation; Android channel `chat`. |

Both clients keep the reliability rules above (resend with the same `clientMsgId`, catch up with
`afterSeq` after every `auth.ok`, backoff 1 s → 30 s) and only send `message.read` while the
conversation is on screen.

## Operations notes

- Files live in `Upload/Chat/{conversationId}/` (encrypted). Back them up together with the database.
  Deleting a message removes its file.
- An open socket is authenticated once, when it connects. Logging out of all devices, or suspending a
  therapist, takes effect on that socket's next reconnect. REST calls are checked every time.
- Sends and receipts use the same database transaction rules as the REST routes, so mixing REST and the
  socket is fine.

## Not built yet

| Item | Notes |
|---|---|
| Group chats | turned off by policy; the tables and service support them (`policy.check_group_creator`) |
| Search | text is encrypted, so SQL `LIKE` can't work; would need a blind index or a search service |
| Online / last-seen indicator | presence exists in `realtime.online_users()` and could be exposed as an event |
| Per-user "chat push off" switch | today per conversation (`mute`); a `CHAT` notification category could be added |
| Audio / video calls | signalling could reuse the socket (`call.*` events) with media through e.g. LiveKit |
