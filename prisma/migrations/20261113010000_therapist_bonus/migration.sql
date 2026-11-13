-- Cash bonuses for therapists (referral bonuses first). Counted into the
-- withdrawable balance once released; see docs/earnings_payouts.md.

-- CreateTable
CREATE TABLE "TherapistBonus" (
    "id" TEXT NOT NULL,
    "therapistId" TEXT NOT NULL,
    "amount" DECIMAL(12,2) NOT NULL,
    "type" TEXT NOT NULL,
    "status" TEXT NOT NULL DEFAULT 'ACTIVE',
    "refType" TEXT,
    "refId" TEXT,
    "refereeId" TEXT,
    "reason" TEXT,
    "idempotencyKey" TEXT NOT NULL,
    "releaseAt" TIMESTAMP(3) NOT NULL,
    "reversedAt" TIMESTAMP(3),
    "reversedReason" TEXT,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "TherapistBonus_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE UNIQUE INDEX "TherapistBonus_idempotencyKey_key" ON "TherapistBonus"("idempotencyKey");

-- CreateIndex
CREATE INDEX "TherapistBonus_therapistId_status_idx" ON "TherapistBonus"("therapistId", "status");

-- CreateIndex
CREATE INDEX "TherapistBonus_refType_refId_idx" ON "TherapistBonus"("refType", "refId");

-- CreateIndex
CREATE INDEX "TherapistBonus_refereeId_idx" ON "TherapistBonus"("refereeId");

-- AddForeignKey
ALTER TABLE "TherapistBonus" ADD CONSTRAINT "TherapistBonus_therapistId_fkey" FOREIGN KEY ("therapistId") REFERENCES "Therapist"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
