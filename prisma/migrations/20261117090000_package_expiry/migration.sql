-- How long a package stays usable after purchase, and when each purchase runs out.
ALTER TABLE "Package" ADD COLUMN "validityMonths" INTEGER NOT NULL DEFAULT 2;

ALTER TABLE "PackagePurchase" ADD COLUMN "expiresAt" TIMESTAMP(3);

-- Purchases already paid for were sold without an expiry. Counting from their
-- purchase date would expire some of them (and call off their booked visits)
-- the moment this deploys, so they get the default two months from today.
UPDATE "PackagePurchase"
SET "expiresAt" = CURRENT_TIMESTAMP + INTERVAL '2 months'
WHERE "purchasedAt" IS NOT NULL AND "expiresAt" IS NULL;

CREATE INDEX "PackagePurchase_status_expiresAt_idx" ON "PackagePurchase"("status", "expiresAt");
