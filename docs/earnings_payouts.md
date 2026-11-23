# Therapist earnings and payouts

How a therapist's withdrawable money is worked out, how she asks for it, and how
the payout team pays it. Contract for the mobile and web clients; the rules live
in `app/services/earnings_balance.py` and are unit-tested there.

## What counts as withdrawable

Computed on the fly from sessions, payments and payout requests; nothing is cached.

- **Earned session:** `Session.status = COMPLETED`, therapist = the caller, with an
  online-paid `Payment` on that session: `method` is not `CASH`, `provider` is set
  and is not `manual`, and `status` is `COMPLETED`, `REFUND_PENDING` or
  `PARTIALLY_REFUNDED`. `REFUNDED`, `PENDING`, `FAILED`, `CANCELLED`, cash and
  manual never count. A session counts once; with several qualifying payments the
  one with the latest `paidAt` stands for it.
- **Package visits:** a package is paid once, up front, by one `Payment` that
  belongs to the `PackagePurchase` (`Payment.packagePurchaseId`) and to no single
  visit. A completed visit with a `packagePurchaseId` counts when that payment
  qualifies by the same rules, and earns its own `fee` (the purchase price over
  its visits). Cancelling a package refunds only the visits not yet done, so
  `amountRefunded` on a package payment never reduces a completed visit.
- **Earned amount:** the session `fee` (a Float, converted through its text and
  rounded to 2 decimals). The platform fee is added on top of the fee and a
  discount is the platform's cost, so neither changes the therapist's share. A
  payment with money refunded takes `amountRefunded / amount` off the fee
  (never below 0).
- **Hold:** a session is released once `endedAt` (the session date when the visit
  was never ended) is at least `PAYOUT_HOLD_DAYS` (7) old, compared in Nepal time.
  Until then its money is `onHold`. The patient's word on the visit changes
  that (SCRUM-130, `docs/session_completion.md`): a session the patient
  **confirmed** (`patientConfirmedAt`) is released at once, before the hold
  ends; one the patient **disputed** (`completionDisputedAt`) and nobody
  confirmed is never released, however old, until an admin confirms it. A
  session with neither (everything completed before that shipped) is released
  after the hold as above. A confirmation never revives a cash or refunded
  visit: only the qualifying-payment rules above decide whether a session earns.
- Cash/manual visits (COMPLETED, no qualifying online payment, not fully refunded)
  count their fee as `cashEarned`: no hold, never withdrawable. The summary's
  `totalEarned` and `monthly` include it (`monthly[].cash` is that part); the
  payout ledger below and the admin `therapistBalance` do not.
- `totalEarned` = released earned; `withdrawn` = PAID requests; `inProgress` =
  REQUESTED + APPROVED requests; `available = max(0, totalEarned - withdrawn -
  inProgress)`. So `totalEarned = withdrawn + inProgress + available`. A REJECTED
  request returns its money to `available` by itself.
- **Monthly chart:** the last six Nepal-time calendar months, oldest first, by the
  month of `endedAt`, released and on-hold money together (so an early
  confirmation changes when money is available, not which month it is charted
  in). The last one is the current month and has `partial: true`.

- **Bonuses:** `TherapistBonus` rows (points a therapist redeemed into earnings, type `REDEMPTION`; see `docs/referrals.md`)
  add to the same totals. An `ACTIVE` bonus is `onHold` until its `releaseAt`
  (a redemption is released at once), then counts in `totalEarned`; a `REVERSED` one
  never counts. In the chart a bonus falls in the Nepal month it was created.
  `bonusEarned` / `bonusOnHold` (and `monthly[].bonus`) show the bonus part.

**Known gap:** a refund that lands after the money was withdrawn can push
`totalEarned - withdrawn` below zero. `available` clamps at 0 and nothing claws the
difference back; the payout team has to settle it by hand.

## Config

`PAYOUT_MIN_NPR` (1000) and `PAYOUT_MAX_NPR` (30000) bound a single request;
`PAYOUT_HOLD_DAYS` (7). All three are in `.env.example` and `Settings`.

## Therapist endpoints

All need an approved therapist. A therapist who is not approved gets 403 `Your account is pending verification. This unlocks once an admin approves your profile.` (or `Your application was not approved. Please contact support.` once rejected) from the shared auth dependency, the same answer every other working endpoint gives her; it is not a 401, which clients treat as "session expired" (see `docs/therapist_verification_access.md`). Any other role, or a therapist account with no profile, gets 403. Money is rupees, JSON numbers with
at most 2 decimals.

| Method + path | Notes |
|---|---|
| `GET /therapist/earnings/summary` | `{available, totalEarned, withdrawn, inProgress, onHold, bonusEarned, bonusOnHold, cashEarned, holdDays, limits:{min,max}, monthly:[{month:"2026-06", amount, partial, bonus, cash}], recentPayouts:[PayoutOut x3]}` |
| `GET /therapist/payout-accounts` | Active accounts, numbers masked. |
| `POST /therapist/payout-accounts` | `{type: ESEWA\|KHALTI\|BANK, number, bankName?}` -> 201. 422 invalid; 409 duplicate or already five. |
| `DELETE /therapist/payout-accounts/{id}` | 204 (soft delete); 404; 409 while a REQUESTED or APPROVED payout uses it. |
| `POST /therapist/payouts` | `{amount, accountId, idempotencyKey}` -> 201 `PayoutOut`; an exact replay of the key answers 200 with the same body; the same key with another amount or account is 409. 400 below the minimum, above the maximum, `Insufficient balance`; 404 account. |
| `GET /therapist/payouts` | `status=ALL\|IN_PROGRESS\|PAID\|REJECTED`, `limit` (default 20, max 100), `cursor` (the id of the last row; 400 if unknown) -> `{items, counts:{all,inProgress,paid,rejected}, totalPaidOut, available, nextCursor}`. |
| `GET /therapist/payouts/{id}` | `PayoutOut` plus `timeline:[{step, at, state}]`; 404 for anyone else's. |
| `GET /therapist/earnings/payouts` | **Deprecated, unchanged.** A monthly list derived from completed sessions; it is not real payouts (it counts cash-paid visits too, and has no hold and no requests). It stays for released apps; new clients do not call it. |

`PayoutOut`: `{id, reference, amount, status, displayStatus, account:{type,label,maskedNumber}, requestedAt, approvedAt, paidAt, rejectedAt, rejectReason, paidReference}`. `status` is REQUESTED, APPROVED, PAID or REJECTED; `displayStatus` shows REQUESTED and APPROVED as `IN_PROGRESS`. `reference` is `PO-` and the number from the Postgres sequence `payout_reference_seq`, at least four digits (`PO-0419`).

Timeline steps: REQUESTED done; APPROVED waiting until approved; SENDING waiting, then current while APPROVED, then done; PAID waiting until paid. A rejected request shows only the steps it went through, ending in REJECTED.

### Payout accounts

ESEWA and KHALTI take a Nepali mobile (spaces, dashes, `+977`, `977`, `00977` are accepted; stored as the ten digits `9[678]xxxxxxxx`); BANK takes 6 to 25 digits and a `bankName` of 2 to 60 characters. Masks: wallet `98•••••210`, bank `••••3921`. `label` is `eSewa`, `Khalti` or the bank name. The full number is stored plain (the payout team needs it) and is returned only by the admin detail endpoint; it is in no therapist response, notification or audit entry. At most five active accounts per therapist; the same type and number twice is a 409. The account must be in the therapist's own name: the payout team checks it when paying and rejects a mismatch.

### Creating a request is atomic

`POST /therapist/payouts` takes `pg_advisory_xact_lock(hashtext(therapist_id))` inside one transaction, then looks the idempotency key up, checks the account, recomputes `available` from the database and inserts. Two simultaneous requests are therefore checked one after the other and cannot overdraw. Adding or removing an account takes the same lock. A new request also creates an `AdminNotification` (category `payout`).

## Deleting an account

Payout history is financial record and is retained. A therapist with any payout request (in flight, paid or rejected) cannot be deleted: `POST /auth/delete-account`, `DELETE /therapists/{id}`, `DELETE /admin/therapists/{id}` and `DELETE /admin/performance/{id}` answer 409 `This account has payout history and cannot be deleted; contact support` (the check is in `app/services/payout_retention.py`). `PayoutRequest.therapistId` and `PayoutAccount.therapistId` are `ON DELETE RESTRICT` (migration `20261110020000_payout_restrict`) so no cascade can remove the rows either. A therapist with saved accounts but no request has her accounts removed as part of the delete. The owner may prefer a soft delete (deactivate the account, keep the rows) instead of a refusal: that is a product decision, not made here.

## Admin endpoints (admin guard, under `/api/v1`)

| Method + path | Notes |
|---|---|
| `GET /admin/payout-requests` | `status=ALL\|REQUESTED\|APPROVED\|PAID\|REJECTED`, `search` (reference, therapist account name or profile name), `limit`, `cursor` -> `{items, counts:{all,requested,approved,paid,rejected}, nextCursor}`. Numbers masked. |
| `GET /admin/payout-requests/{id}` | `PayoutOut` plus `therapist:{id,name,email,phone,profileName}`, `account:{type,label,number,bankName}` (the **full** number), `approvedBy`, `paidBy`, `rejectedBy` (`{id,name}` or null) and `therapistBalance:{available,totalEarned,withdrawn,inProgress}`. |
| `POST /admin/payout-requests/{id}/approve` | REQUESTED -> APPROVED. 409 `Payout is no longer requested`. |
| `POST /admin/payout-requests/{id}/mark-paid` | `{paidReference?}` (at most 100 characters). APPROVED -> PAID. 409 `Payout must be approved first`. |
| `POST /admin/payout-requests/{id}/reject` | `{reason}` (5 to 300 characters). REQUESTED or APPROVED -> REJECTED. 409 once PAID or REJECTED. |

Each transition is a compare-and-set on the old status (`update_many` filtered on it, then the changed-row count is checked), so two admins cannot both win; the loser gets a 409 and writes nothing. The winner writes an `ActivityLog` entry (`APPROVE_PAYOUT`, `MARK_PAYOUT_PAID`, `REJECT_PAYOUT`) and notifies the therapist.

## Notifications

`PAYOUT_APPROVED`, `PAYOUT_PAID`, `PAYOUT_REJECTED` (therapist, category `PAYMENTS`, `refType` `PAYOUT`, `refId` the request id). They are feed-only by default: the templates have `push_default=False`, and an admin can switch push on in the template editor. See [notification_types.md](notification_types.md).

## Deploys that use `prisma db push`

`docker-compose.yml` and `docker-compose.prod.yml` start the API with `prisma db push`, not `prisma migrate deploy`. `db push` makes the tables match `schema.prisma` and runs no migration SQL, so two things from migration `20261110010000_payout_accounts_requests` would never exist on such a database:

- the sequence `payout_reference_seq`, which numbers the payout reference (`PO-0419`); without it every payout request fails with a 500;
- the partial unique index `PayoutAccount_active_number_key`, which stops the same therapist adding the same account twice at the same moment. It is not in `schema.prisma`, so `db push` treats it as drift and can drop it on a later start.

The API therefore creates both when it starts (`ensure_payout_objects` in `app/services/payout_schema.py`, called from the lifespan right after the database connects), so no deploy step is needed. The statements are idempotent and do nothing on a database that `migrate deploy` built. If either cannot be created (a missing permission, duplicate active accounts in the data) the API **refuses to start** and logs why, because serving without the sequence would fail every payout request. This is the SQL it runs, kept identical to the migration (a test compares them):

```sql
CREATE SEQUENCE IF NOT EXISTS "payout_reference_seq" START 1;

CREATE UNIQUE INDEX IF NOT EXISTS "PayoutAccount_active_number_key"
  ON "PayoutAccount" ("therapistId", "type", "number")
  WHERE "deletedAt" IS NULL;
```

The cleaner long-term path is to deploy with `prisma migrate deploy`; moving the compose files over is the owner's decision. With migrations, `prisma migrate dev` will offer to drop the index: decline.
