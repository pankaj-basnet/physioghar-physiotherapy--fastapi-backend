-- Referral codes become unique: attribution looks the referrer up by code, and
-- a duplicate would make it ambiguous who gets the reward.

-- A clash is vanishingly unlikely (36^8 codes), but if one exists keep the
-- oldest account's code and clear the others; the app re-issues a code lazily
-- the next time those users open their referral screen.
UPDATE "User" u
SET "referralCode" = NULL
WHERE u."referralCode" IS NOT NULL
  AND EXISTS (
    SELECT 1 FROM "User" o
    WHERE o."referralCode" = u."referralCode"
      AND (o."createdAt", o."id") < (u."createdAt", u."id")
  );

-- DropIndex
DROP INDEX IF EXISTS "User_referralCode_idx";

-- CreateIndex
CREATE UNIQUE INDEX "User_referralCode_key" ON "User"("referralCode");
