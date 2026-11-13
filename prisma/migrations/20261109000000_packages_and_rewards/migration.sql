-- Buyable packages (durations, weekly plan), patients' purchases, and vouchers.
ALTER TABLE "Package" ADD COLUMN "durationOptions" JSONB NOT NULL DEFAULT '[]';
ALTER TABLE "Package" ADD COLUMN "weeklyPlan" JSONB NOT NULL DEFAULT '[]';

CREATE TABLE "PackagePurchase" (
    "id" TEXT NOT NULL,
    "userId" TEXT NOT NULL,
    "packageId" TEXT,
    "packageName" TEXT NOT NULL,
    "weeks" INTEGER NOT NULL,
    "sessionsTotal" INTEGER NOT NULL,
    "sessionsPerWeek" INTEGER NOT NULL,
    "price" INTEGER NOT NULL,
    "discount" INTEGER NOT NULL DEFAULT 0,
    "amount" INTEGER NOT NULL,
    "status" TEXT NOT NULL DEFAULT 'CART',
    "paymentId" TEXT,
    "paymentMethod" TEXT,
    "voucherCode" TEXT,
    "voucherTitle" TEXT,
    "holdExpiresAt" TIMESTAMP(3),
    "purchasedAt" TIMESTAMP(3),
    "therapistId" TEXT,
    "startDate" TIMESTAMP(3),
    "endDate" TIMESTAMP(3),
    "weekdays" TEXT[],
    "visitTime" TEXT,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updatedAt" TIMESTAMP(3) NOT NULL,

    CONSTRAINT "PackagePurchase_pkey" PRIMARY KEY ("id")
);
CREATE INDEX "PackagePurchase_userId_status_idx" ON "PackagePurchase"("userId", "status");
CREATE INDEX "PackagePurchase_status_holdExpiresAt_idx" ON "PackagePurchase"("status", "holdExpiresAt");
ALTER TABLE "PackagePurchase" ADD CONSTRAINT "PackagePurchase_userId_fkey" FOREIGN KEY ("userId") REFERENCES "User"("id") ON DELETE CASCADE ON UPDATE CASCADE;
ALTER TABLE "PackagePurchase" ADD CONSTRAINT "PackagePurchase_packageId_fkey" FOREIGN KEY ("packageId") REFERENCES "Package"("id") ON DELETE SET NULL ON UPDATE CASCADE;
ALTER TABLE "PackagePurchase" ADD CONSTRAINT "PackagePurchase_therapistId_fkey" FOREIGN KEY ("therapistId") REFERENCES "Therapist"("id") ON DELETE SET NULL ON UPDATE CASCADE;

ALTER TABLE "Session" ADD COLUMN "packagePurchaseId" TEXT;
ALTER TABLE "Session" ADD CONSTRAINT "Session_packagePurchaseId_fkey" FOREIGN KEY ("packagePurchaseId") REFERENCES "PackagePurchase"("id") ON DELETE SET NULL ON UPDATE CASCADE;
ALTER TABLE "Payment" ADD COLUMN "packagePurchaseId" TEXT;
ALTER TABLE "Payment" ADD CONSTRAINT "Payment_packagePurchaseId_fkey" FOREIGN KEY ("packagePurchaseId") REFERENCES "PackagePurchase"("id") ON DELETE SET NULL ON UPDATE CASCADE;

CREATE TABLE "RewardVoucher" (
    "id" TEXT NOT NULL,
    "userId" TEXT NOT NULL,
    "code" TEXT NOT NULL,
    "rewardId" TEXT NOT NULL,
    "title" TEXT NOT NULL,
    "scope" TEXT NOT NULL,
    "kind" TEXT NOT NULL,
    "value" INTEGER NOT NULL,
    "pointsCost" INTEGER NOT NULL DEFAULT 0,
    "status" TEXT NOT NULL DEFAULT 'ACTIVE',
    "expiresAt" TIMESTAMP(3) NOT NULL,
    "usedAt" TIMESTAMP(3),
    "refType" TEXT,
    "refId" TEXT,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "RewardVoucher_pkey" PRIMARY KEY ("id")
);
CREATE UNIQUE INDEX "RewardVoucher_code_key" ON "RewardVoucher"("code");
CREATE INDEX "RewardVoucher_userId_status_idx" ON "RewardVoucher"("userId", "status");
CREATE INDEX "RewardVoucher_refType_refId_idx" ON "RewardVoucher"("refType", "refId");
ALTER TABLE "RewardVoucher" ADD CONSTRAINT "RewardVoucher_userId_fkey" FOREIGN KEY ("userId") REFERENCES "User"("id") ON DELETE CASCADE ON UPDATE CASCADE;
