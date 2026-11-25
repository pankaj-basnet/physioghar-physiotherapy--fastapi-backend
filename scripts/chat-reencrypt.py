"""Re-encrypt chat data with the newest key after a key rotation.

1. Put the new key first in CHAT_ENCRYPTION_KEYS (``new:KEY,old:KEY``), restart the API.
2. Run this until it reports nothing left:

       uv run scripts/chat-reencrypt.py --dry-run
       uv run scripts/chat-reencrypt.py

3. Remove the old key from CHAT_ENCRYPTION_KEYS and restart.

Safe to re-run and to run while the API serves traffic: each value is
re-encrypted on its own, and a value already under the newest key is skipped.
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from prisma import Prisma

BATCH = 500


async def main(dry_run: bool) -> int:
    from app.services.chat import crypto
    from app.services.chat.service import _storage_path

    ring = crypto.keyring()
    primary = ring.primary_id
    counts = {"titles": 0, "messages": 0, "file names": 0, "files": 0}

    def stale(value: str | None) -> bool:
        return value is not None and crypto.text_key_id(value) != primary

    db = Prisma()
    await db.connect()
    try:
        for conv in await db.chatconversation.find_many(where={"title": {"not": None}}):
            if stale(conv.title):
                counts["titles"] += 1
                if not dry_run:
                    ctx = crypto.conversation_context(conv.id)
                    plain = crypto.decrypt_text(conv.title, ctx)
                    await db.chatconversation.update(
                        where={"id": conv.id}, data={"title": crypto.encrypt_text(plain, ctx)}
                    )

        skip = 0
        while True:
            rows = await db.chatmessage.find_many(
                where={"body": {"not": None}}, order={"id": "asc"}, skip=skip, take=BATCH
            )
            if not rows:
                break
            skip += len(rows)
            for msg in rows:
                if stale(msg.body):
                    counts["messages"] += 1
                    if not dry_run:
                        ctx = crypto.conversation_context(msg.conversationId)
                        plain = crypto.decrypt_text(msg.body, ctx)
                        await db.chatmessage.update_many(
                            where={"id": msg.id, "body": msg.body},  # skip if edited meanwhile
                            data={"body": crypto.encrypt_text(plain, ctx)},
                        )

        for att in await db.chatattachment.find_many():
            ctx = crypto.file_context(att.id)
            if stale(att.fileName):
                counts["file names"] += 1
                if not dry_run:
                    plain = crypto.decrypt_text(att.fileName, ctx)
                    await db.chatattachment.update(
                        where={"id": att.id}, data={"fileName": crypto.encrypt_text(plain, ctx)}
                    )
            path = _storage_path(att.conversationId, att.storageKey)
            if not path.exists():
                continue
            blob = path.read_bytes()
            if crypto.bytes_key_id(blob) != primary:
                counts["files"] += 1
                if not dry_run:
                    sealed = crypto.encrypt_bytes(crypto.decrypt_bytes(blob, ctx), ctx)
                    tmp = path.with_suffix(".tmp")
                    tmp.write_bytes(sealed)
                    tmp.replace(path)
    finally:
        await db.disconnect()

    total = sum(counts.values())
    verb = "Would re-encrypt" if dry_run else "Re-encrypted"
    print(f"{verb}: " + ", ".join(f"{n} {k}" for k, n in counts.items()))
    if total == 0:
        print(f"Nothing left to do: everything is under key {primary!r}.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="count only, change nothing")
    sys.exit(asyncio.run(main(parser.parse_args().dry_run)))
