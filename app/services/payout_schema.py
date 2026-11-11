"""Database objects the payout code needs that Prisma cannot express.

The migration `20261110010000_payout_accounts_requests` creates them, but the
compose files start the API with `prisma db push`, which runs no migration SQL
(and can drop the index again as drift). So the API makes sure of them at
startup. Both statements are no-ops on a database `migrate deploy` built.
"""

from app.logging_config import logger
from prisma import Prisma

PAYOUT_SCHEMA_SQL = (
    'CREATE SEQUENCE IF NOT EXISTS "payout_reference_seq" START 1',
    (
        'CREATE UNIQUE INDEX IF NOT EXISTS "PayoutAccount_active_number_key" '
        'ON "PayoutAccount" ("therapistId", "type", "number") WHERE "deletedAt" IS NULL'
    ),
)


async def ensure_payout_objects(db: Prisma) -> None:
    """Create the payout sequence and partial unique index if they are missing.

    Raises when either cannot be created: without the sequence every payout
    request would answer 500, so the API must not start serving.
    """
    for statement in PAYOUT_SCHEMA_SQL:
        try:
            await db.execute_raw(statement)
        except Exception:
            logger.exception("payout database objects could not be ensured")
            raise
