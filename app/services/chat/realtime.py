"""WebSocket fan-out and presence.

Every open socket is registered here under its user id. ``publish`` delivers an
event to all sockets of the given users:

* **Single process** (default): straight to the local sockets.
* **CHAT_REDIS_ENABLED=true**: through one Redis pub/sub channel, so a user
  connected to another worker or server still gets it. Every process
  (including the sender's) delivers from the channel, so there is one path.

Presence ("does this user have an open socket anywhere?") decides who gets a
push. Locally it is the registry; with Redis it is a sorted set per user of
connection ids scored by expiry, refreshed on every ping, so a crashed worker's
connections drop out within ``PRESENCE_TTL_SECONDS``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from typing import Any, Protocol

from pydantic_core import to_jsonable_python

from app.config import settings

logger = logging.getLogger(__name__)

CHANNEL = "pvc:chat:events"
PRESENCE_KEY = "pvc:chat:online:{user_id}"
# Clients ping every 25 s; three missed pings and the connection counts as gone.
PRESENCE_TTL_SECONDS = 75


class Socket(Protocol):
    async def send_json(self, data: Any) -> None: ...


class Connection:
    """One open socket of one user. Sends are serialised so frames never interleave."""

    def __init__(self, user_id: str, socket: Socket):
        self.id = uuid.uuid4().hex
        self.user_id = user_id
        self._socket = socket
        self._lock = asyncio.Lock()

    async def send(self, event: dict) -> bool:
        # Encoding errors are bugs and must surface, so encode outside the try.
        payload = to_jsonable_python(event)
        try:
            async with self._lock:
                await self._socket.send_json(payload)
            return True
        except Exception:
            # Closed under us; the receive loop unregisters it.
            return False


def event(type_: str, data: dict) -> dict:
    return {"type": type_, "data": data}


class Realtime:
    def __init__(self) -> None:
        self._local: dict[str, set[Connection]] = {}
        self._redis = None
        self._listener: asyncio.Task | None = None

    # -- lifecycle --------------------------------------------------------

    @property
    def uses_redis(self) -> bool:
        return self._redis is not None

    async def start(self) -> None:
        if not settings.chat_redis_enabled or self._redis is not None:
            return
        import redis.asyncio as aioredis

        client = aioredis.from_url(settings.redis_url, decode_responses=True)
        await client.ping()
        pubsub = client.pubsub()
        await pubsub.subscribe(CHANNEL)
        self._redis = client
        self._listener = asyncio.create_task(self._listen(pubsub))
        logger.info("chat realtime using redis pub/sub")

    async def stop(self) -> None:
        if self._listener is not None:
            self._listener.cancel()
            await asyncio.gather(self._listener, return_exceptions=True)
            self._listener = None
        if self._redis is not None:
            await self._redis.aclose()
            self._redis = None

    async def _listen(self, pubsub) -> None:
        while True:
            try:
                async for raw in pubsub.listen():
                    if raw.get("type") != "message":
                        continue
                    try:
                        payload = json.loads(raw["data"])
                    except (TypeError, ValueError):
                        continue
                    await self._deliver_local(
                        payload.get("users", []),
                        payload.get("event", {}),
                        payload.get("exclude"),
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("chat redis listener failed; retrying")
                await asyncio.sleep(1)

    # -- registry ---------------------------------------------------------

    async def register(self, conn: Connection) -> None:
        self._local.setdefault(conn.user_id, set()).add(conn)
        await self.touch(conn)

    async def unregister(self, conn: Connection) -> None:
        conns = self._local.get(conn.user_id)
        if conns is not None:
            conns.discard(conn)
            if not conns:
                del self._local[conn.user_id]
        if self._redis is not None:
            try:
                await self._redis.zrem(PRESENCE_KEY.format(user_id=conn.user_id), conn.id)
            except Exception:
                logger.warning("chat presence cleanup failed", exc_info=True)

    async def touch(self, conn: Connection) -> None:
        """Refresh presence; called on connect and on every ping."""
        if self._redis is None:
            return
        key = PRESENCE_KEY.format(user_id=conn.user_id)
        try:
            await self._redis.zadd(key, {conn.id: time.time() + PRESENCE_TTL_SECONDS})
            await self._redis.expire(key, PRESENCE_TTL_SECONDS * 2)
        except Exception:
            logger.warning("chat presence refresh failed", exc_info=True)

    def local_count(self, user_id: str) -> int:
        return len(self._local.get(user_id, ()))

    async def online_users(self, user_ids: list[str]) -> set[str]:
        if self._redis is None:
            return {uid for uid in user_ids if self._local.get(uid)}
        online: set[str] = set()
        now = time.time()
        for uid in user_ids:
            key = PRESENCE_KEY.format(user_id=uid)
            try:
                await self._redis.zremrangebyscore(key, "-inf", now)
                if await self._redis.zcard(key):
                    online.add(uid)
            except Exception:
                # Unknown: treat as offline, a duplicate push beats a lost one.
                logger.warning("chat presence lookup failed", exc_info=True)
        return online

    # -- delivery ---------------------------------------------------------

    async def publish(
        self, user_ids, evt: dict, *, exclude: Connection | None = None
    ) -> None:
        users = sorted(set(user_ids))
        exclude_id = exclude.id if exclude is not None else None
        if self._redis is not None:
            try:
                await self._redis.publish(
                    CHANNEL,
                    json.dumps(
                        to_jsonable_python({"users": users, "event": evt, "exclude": exclude_id})
                    ),
                )
                return
            except Exception:
                logger.exception("chat redis publish failed; delivering locally only")
        await self._deliver_local(users, evt, exclude_id)

    async def _deliver_local(self, user_ids, evt: dict, exclude_id: str | None) -> None:
        targets = [
            conn
            for uid in user_ids
            for conn in list(self._local.get(uid, ()))
            if conn.id != exclude_id
        ]
        if targets:
            await asyncio.gather(*(conn.send(evt) for conn in targets))


realtime = Realtime()
