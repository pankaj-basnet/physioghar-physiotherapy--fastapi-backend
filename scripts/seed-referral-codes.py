"""
Give a referral code to every patient and therapist that doesn't have one yet.

Safe to re-run. Therapists used to get a code only when they first opened the
dashboard, so this also backfills them.
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from prisma import Prisma
from prisma.errors import UniqueViolationError

from app.services.patient import generate_referral_code


async def main():
    db = Prisma(auto_register=True)
    await db.connect()

    users = await db.user.find_many(
        where={"role": {"in": ["PATIENT", "THERAPIST"]}, "referralCode": None}
    )

    if not users:
        print("All patients and therapists already have referral codes.")
        await db.disconnect()
        return

    added = 0
    for u in users:
        for _ in range(5):
            code = generate_referral_code()
            try:
                await db.user.update(where={"id": u.id}, data={"referralCode": code})
            except UniqueViolationError:
                continue
            added += 1
            print(f"ADDED referral code {code} → {u.email} ({u.role})")
            break
        else:
            print(f"FAILED to allocate a code for {u.email}")

    await db.disconnect()
    print(f"\n{added} referral codes added.")


if __name__ == "__main__":
    asyncio.run(main())
