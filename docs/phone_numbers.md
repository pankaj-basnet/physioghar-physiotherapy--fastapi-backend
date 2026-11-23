# Phone numbers

One phone per user, Nepali mobiles only, written through one helper.

## Format

- `User.phone`: the display value, always the 10-digit national form (`9841234567`), or null.
- `User.phoneE164`: `+9779841234567`, or null. This is the key SMS and the uniqueness index use.
- `User.phoneVerifiedAt`: set when the *current* number was verified by SMS code, null otherwise.
- `PatientProfile.phone` mirrors `User.phone` (empty string when the user has none). `GET /patients/me/profile` returns `User.phone` and only falls back to the profile copy when the user row has none.
- `UserResponse` (login, signup, `/auth/me`, `PUT /auth/me`, admin user lists) has `phoneVerified: bool`, true iff `phoneVerifiedAt` is set. The timestamp itself is never serialised and no request model accepts `phoneVerified`.

## Normaliser (`app/services/phone.py`)

`normalize_nepal_mobile(raw)` returns `Normalized(national, e164)` or `None`. It accepts spaces, dashes, dots, parentheses, `+977`, `977`, `00977` and a leading `0`. A number is valid only when the national part is 10 digits starting `96`, `97` or `98`. Landlines (`01-4xxxxxx`), 9 or 11 digits, letters and other countries are `None`. `mask_phone` gives `98****1234` for logs and admin lists; `national_from_e164` strips `+977`.

Invalid non-empty input is HTTP 422 with message `Enter a valid Nepali mobile number` (`InvalidPhoneError`, an `HTTPException`). Request models call `validate_phone_input` so the check runs before anything is written; empty or absent input behaves as it did before for each model.

## Writing a phone

`set_user_phone(db, user_id, raw, allow_clear=False)` is the only way an existing user's phone changes. It stores `phone` and `phoneE164`, sets `phoneVerifiedAt` to null when the number changed (not when the same number is sent again in another format), and mirrors the number to the patient profile with one `update_many`. Empty input clears the number only when the caller passes `allow_clear=True`.

Creating a user has no row to update, so signup, admin create-therapist and admin invite put `phone_columns(raw, allow_clear=True)` straight into `user.create`, and `scripts/seed-users.py` puts `phone_columns(phone)` into its `user.create` so seeded accounts get a `phoneE164` too.

| Writer | Route / function | Empty input |
|---|---|---|
| Signup (patient, therapist) | `POST /auth/signup` | no phone stored |
| Own profile | `PUT /auth/me` | `""` clears |
| Patient onboarding | `save_onboarding_progress` (`/patients/me/onboarding[/progress]`) | ignored, number kept |
| Patient profile row | `upsert_patient_profile` | never writes a phone; creates the profile from `User.phone` |
| Admin patient / therapist edit | `update_admin_patient`, `update_admin_therapist` | `""` clears |
| Admin create therapist, invite admin | `create_therapist_by_admin`, `POST /admin/team/invite` | no phone stored |
| Therapist own profile | `update_therapist_profile` | `""` clears |
| Therapist application resume | `update_therapist_application` | ignored, number kept |

Not user phones, so unchanged: clinic phones (a clinic's contact number may be a mobile or a landline, `normalize_clinic_phone` in the same module), `Verification.phone` set from the uploader's own (already normalised) number, family-member and emergency-contact phones (they keep their own rules).

## Unique on verified

Migration `20261107090000_phone_identity` creates `User_phoneE164_verified_key`, a unique index on `phoneE164` where `phoneVerifiedAt IS NOT NULL`. Two accounts may hold the same unverified number; only one may have it verified. Prisma cannot express a partial index, so it is absent from `schema.prisma`; `prisma migrate dev` will offer to drop it, decline. `POST /auth/phone/verify-otp` also refuses (409) a number another account already has verified, and SMS sign-in and reset treat a number with more than one verified holder as ineligible, so a database without the index cannot pick an account arbitrarily; see "Deploys that use `prisma db push`".

## Backfill

The same migration rewrites existing rows whose `phone` is clearly a Nepali mobile: after dropping spaces, dashes, dots and parentheses, an optional `+977` (the only place a `+` may be), `977` or `00977`, an optional `0`, then `9[678]` plus 8 digits. Those get `phone` = 10 digits and `phoneE164` set. Every other row is untouched (`phoneE164` null, `phone` as stored). The rule is a subset of the runtime normaliser's: it may skip a number the normaliser would convert (for example `+00977...` or a Unicode space), never convert one it rejects and never to a different number. `test/test_phone_backfill_sql.py` reads the three patterns out of the SQL file and checks that against the normaliser. `PatientProfile.phone` is not backfilled; it follows the user's number on the next write.

## Deploys that use `prisma db push`

`docker-compose.yml` and `docker-compose.prod.yml` start the API with `prisma db push`, not `prisma migrate deploy`. `db push` makes the tables match `schema.prisma` and runs no migration SQL, so the partial unique index and the backfill above never happen, and because the index is not in `schema.prisma`, `db push` treats it as drift and can drop it again on any later start. Without the index two accounts can hold the same number as verified. The API guards against that without the index (verifying a number another account has verified answers 409, and SMS sign-in and reset treat a number with more than one verified holder as unknown and log an ERROR with the masked number), but the index is the real protection.

On such a database run this once, in this order, with `psql` against the API database:

```sql
-- 1. Verified numbers held by more than one account. Resolve each (set
--    "phoneVerifiedAt" to NULL on all but the real owner) before step 2, or the
--    index cannot be created.
SELECT "phoneE164", count(*) AS accounts, array_agg("id") AS user_ids
FROM "User"
WHERE "phoneVerifiedAt" IS NOT NULL AND "phoneE164" IS NOT NULL
GROUP BY "phoneE164"
HAVING count(*) > 1;

-- 2. The index.
CREATE UNIQUE INDEX IF NOT EXISTS "User_phoneE164_verified_key"
  ON "User" ("phoneE164")
  WHERE "phoneVerifiedAt" IS NOT NULL;

-- 3. The backfill, the same statement as in the migration.
UPDATE "User" AS u
SET "phone" = m."national",
    "phoneE164" = '+977' || m."national"
FROM (
  SELECT "id",
         regexp_replace(
           regexp_replace("phone", '[[:space:]().-]', '', 'g'),
           '^(\+977|977|00977)?0?(9[678][0-9]{8})$',
           '\2'
         ) AS "national"
  FROM "User"
  WHERE regexp_replace("phone", '[[:space:]().-]', '', 'g')
        ~ '^(\+977|977|00977)?0?9[678][0-9]{8}$'
) AS m
WHERE u."id" = m."id";

-- 4. Rows that have a phone but still no "phoneE164": the backfill left them
--    alone because they are not clearly a Nepali mobile. The user fixes the
--    number in the app, or an admin edits it.
SELECT "id", "role", "phone"
FROM "User"
WHERE "phone" IS NOT NULL AND "phone" <> '' AND "phoneE164" IS NULL;
```

Run step 2 again after any deploy that ran `db push` against a database where the index was dropped (check with `\d "User"`); it is a no-op when the index exists. The lasting fix is to deploy with `prisma migrate deploy`, which needs the database baselined first; moving the compose files over is the owner's decision.
