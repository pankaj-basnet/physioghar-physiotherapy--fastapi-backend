# Therapist earnings and payouts

Rules, endpoints and deploy notes for the earnings screen and the payout queue. This page grows with the feature; the sections below are the parts that exist so far.

## Deploys that use `prisma db push`

`docker-compose.yml` and `docker-compose.prod.yml` start the API with `prisma db push`, not `prisma migrate deploy`. `db push` makes the tables match `schema.prisma` and runs no migration SQL, so two things from migration `20261110010000_payout_accounts_requests` never happen on such a database:

- the sequence `payout_reference_seq`, which numbers the payout reference (`PO-0419`). Without it the first payout request fails with a 500 (`relation "payout_reference_seq" does not exist`);
- the partial unique index `PayoutAccount_active_number_key`, which stops the same therapist adding the same account twice at the same moment. The API checks for a duplicate first, so without the index only a race between two simultaneous adds can slip through. The index is not in `schema.prisma`, so `db push` treats it as drift and can drop it again on a later start.

On such a database run this once with `psql` against the API database (both statements are safe to repeat):

```sql
CREATE SEQUENCE IF NOT EXISTS "payout_reference_seq" START 1;

CREATE UNIQUE INDEX IF NOT EXISTS "PayoutAccount_active_number_key"
  ON "PayoutAccount" ("therapistId", "type", "number")
  WHERE "deletedAt" IS NULL;
```

Run the index statement again after any deploy that ran `db push` (check with `\d "PayoutAccount"`). The lasting fix is to deploy with `prisma migrate deploy`; moving the compose files over is the owner's decision.
