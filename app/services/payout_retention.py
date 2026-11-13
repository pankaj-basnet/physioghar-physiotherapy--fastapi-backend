"""Payout history outlives the account it belongs to.

A payout request is a money record the finance team reconciles against: it must
not vanish because the therapist deleted her account or an admin removed her.
So every way of deleting a therapist (or the user behind her) asks here first,
and the foreign keys are `ON DELETE RESTRICT` as the backstop.
"""

from fastapi import HTTPException, status

from app.services.payout_accounts import lock_therapist_payouts
from prisma import Prisma

REFUSAL = "This account has payout history and cannot be deleted; contact support"


async def prepare_therapist_deletion(db: Prisma, therapist_id: str) -> None:
    """Refuse (409) when she has any payout request; otherwise clear her accounts.

    Her saved accounts are the only payout rows left in that case and would
    block the delete through their own foreign key. Under her payout lock, so a
    request cannot slip in between the check and the clean-up.
    """
    async with db.tx() as tx:
        await lock_therapist_payouts(tx, therapist_id)
        if await tx.payoutrequest.count(where={"therapistId": therapist_id}):
            raise HTTPException(status.HTTP_409_CONFLICT, REFUSAL)
        await tx.payoutaccount.delete_many(where={"therapistId": therapist_id})
        # Bonuses never withdrawn are forfeited with the account; with no payout
        # request, no bonus money ever left, so there is nothing to reconcile.
        await tx.therapistbonus.delete_many(where={"therapistId": therapist_id})


async def prepare_user_deletion(db: Prisma, user_id: str) -> None:
    """The same for a user: a no-op unless the user has a therapist profile."""
    therapist = await db.therapist.find_unique(where={"userId": user_id})
    if therapist:
        await prepare_therapist_deletion(db, therapist.id)
