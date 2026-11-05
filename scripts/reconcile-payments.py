"""Re-check unsettled gateway payments with their providers.

Run on a schedule (every 5-10 minutes), e.g. cron:

    */10 * * * *  cd /app && uv run scripts/reconcile-payments.py

Safe to run concurrently or repeatedly: every change goes through the payment
state machine's compare-and-set, so a payment settles (and its booking is
promoted) exactly once. Every check is recorded as a PaymentEvent.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from prisma import Prisma


async def main() -> int:
    from app.services.notification_events import notify_session_booked
    from app.services.payments.reconciliation import reconcile

    db = Prisma()
    await db.connect()
    try:
        async def notify(session_id: str):
            await notify_session_booked(db, session_id)

        limit = int(os.environ.get("RECONCILE_LIMIT", "100"))
        summary = await reconcile(db, limit=limit, notify=notify)
        print(json.dumps(summary))
        return 1 if summary["results"].get("error") else 0
    finally:
        await db.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
