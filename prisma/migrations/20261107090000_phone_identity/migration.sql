-- Phone identity.
--
-- "phoneE164" is the number in E.164 (+97798XXXXXXXX); "phone" keeps the
-- display value, now in the 10-digit national form. "phoneVerifiedAt" is set
-- when the current number was verified by SMS code and cleared whenever the
-- number changes.
ALTER TABLE "User" ADD COLUMN "phoneE164" TEXT,
ADD COLUMN "phoneVerifiedAt" TIMESTAMP(3);

-- Verified numbers are unique; two accounts may still hold the same unverified
-- number. Prisma cannot express a partial index, so it is deliberately absent
-- from schema.prisma. `prisma migrate dev` will report drift and offer to drop
-- it. Do not accept that.
CREATE UNIQUE INDEX "User_phoneE164_verified_key"
  ON "User" ("phoneE164")
  WHERE "phoneVerifiedAt" IS NOT NULL;

-- Backfill: only a "phone" that is clearly a Nepali mobile is rewritten to the
-- national form and gets a "phoneE164". Spaces, dashes, dots and parentheses
-- are dropped first; what is left must be an optional +977 (the only place a
-- "+" may be), 977 or 00977, an optional 0, then 9[678] and eight more digits.
-- Every other row is left untouched with "phoneE164" NULL. The numbers this
-- converts are a subset of the ones app/services/phone.py accepts, with the
-- same result (test_phone_backfill_sql.py pins that).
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
