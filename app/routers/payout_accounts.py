from fastapi import APIRouter, Depends, status
from prisma import Prisma

from app import get_db
from app.deps import get_payout_therapist
from app.models.payout import (
    PayoutAccountCreate,
    PayoutAccountOut,
    payout_account_out,
)
from app.services.payout_accounts import create_account, list_accounts, remove_account

router = APIRouter(prefix="/therapist/payout-accounts", tags=["Therapist Payouts"])


@router.get("", response_model=list[PayoutAccountOut])
async def get_payout_accounts(
    therapist=Depends(get_payout_therapist),
    db: Prisma = Depends(get_db),
):
    """The therapist's active accounts, numbers masked."""
    return [payout_account_out(a) for a in await list_accounts(db, therapist.id)]


@router.post("", response_model=PayoutAccountOut, status_code=status.HTTP_201_CREATED)
async def add_payout_account(
    data: PayoutAccountCreate,
    therapist=Depends(get_payout_therapist),
    db: Prisma = Depends(get_db),
):
    """Add a wallet or bank account; 409 for a duplicate or past the limit of five."""
    account = await create_account(db, therapist.id, data.type, data.number, data.bankName)
    return payout_account_out(account)


@router.delete("/{account_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_payout_account(
    account_id: str,
    therapist=Depends(get_payout_therapist),
    db: Prisma = Depends(get_db),
):
    """Remove an account; refused while a payout to it is in progress."""
    await remove_account(db, therapist.id, account_id)
