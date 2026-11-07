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

-- Backfill: only a "phone" that is clearly a Nepali mobile (digits plus the
-- usual separators and an optional +977 / 977 / 00977 / 0 prefix, then
-- 9[678] and eight more digits) is rewritten to the national form and gets a
-- "phoneE164". Every other row is left untouched with "phoneE164" NULL.
UPDATE "User" AS u
SET "phone" = m."national",
    "phoneE164" = '+977' || m."national"
FROM (
  SELECT "id",
         regexp_replace(
           regexp_replace("phone", '[^0-9]', '', 'g'),
           '^(00977|977|0)?(9[678][0-9]{8})$',
           '\2'
         ) AS "national"
  FROM "User"
  WHERE "phone" ~ '^[0-9+()[:space:].-]+$'
    AND regexp_replace("phone", '[^0-9]', '', 'g') ~ '^(00977|977|0)?9[678][0-9]{8}$'
) AS m
WHERE u."id" = m."id";
