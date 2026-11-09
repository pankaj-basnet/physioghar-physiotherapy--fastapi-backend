-- Therapist payouts: the accounts money is sent to, and the withdrawal requests.
--
-- `PayoutAccount_active_number_key` is a partial unique index (one active row
-- per therapist, type and number; a removed account frees its number). Prisma
-- cannot express it, so it is absent from schema.prisma and `prisma migrate dev`
-- will offer to drop it: decline.
--
-- `payout_reference_seq` numbers the human-facing reference ("PO-0419"). It is
-- not in schema.prisma either; a gap in the numbers (a rolled-back request) is
-- harmless, a repeat is impossible.

-- CreateTable
CREATE TABLE "PayoutAccount" (
    "id" TEXT NOT NULL,
    "therapistId" TEXT NOT NULL,
    "type" TEXT NOT NULL,
    "number" TEXT NOT NULL,
    "bankName" TEXT,
    "deletedAt" TIMESTAMP(3),
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "PayoutAccount_pkey" PRIMARY KEY ("id")
);

-- CreateTable
CREATE TABLE "PayoutRequest" (
    "id" TEXT NOT NULL,
    "reference" TEXT NOT NULL,
    "therapistId" TEXT NOT NULL,
    "accountId" TEXT NOT NULL,
    "accountType" TEXT NOT NULL,
    "accountLabel" TEXT NOT NULL,
    "accountNumber" TEXT NOT NULL,
    "accountBankName" TEXT,
    "amount" DECIMAL(12,2) NOT NULL,
    "status" TEXT NOT NULL DEFAULT 'REQUESTED',
    "idempotencyKey" TEXT NOT NULL,
    "requestedAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "approvedAt" TIMESTAMP(3),
    "approvedBy" TEXT,
    "paidAt" TIMESTAMP(3),
    "paidBy" TEXT,
    "paidReference" TEXT,
    "rejectedAt" TIMESTAMP(3),
    "rejectedBy" TEXT,
    "rejectReason" TEXT,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updatedAt" TIMESTAMP(3) NOT NULL,

    CONSTRAINT "PayoutRequest_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE INDEX "PayoutAccount_therapistId_idx" ON "PayoutAccount"("therapistId");

-- CreateIndex
CREATE UNIQUE INDEX "PayoutRequest_reference_key" ON "PayoutRequest"("reference");

-- CreateIndex
CREATE INDEX "PayoutRequest_therapistId_status_idx" ON "PayoutRequest"("therapistId", "status");

-- CreateIndex
CREATE INDEX "PayoutRequest_status_requestedAt_idx" ON "PayoutRequest"("status", "requestedAt");

-- CreateIndex
CREATE UNIQUE INDEX "PayoutRequest_therapistId_idempotencyKey_key" ON "PayoutRequest"("therapistId", "idempotencyKey");

-- AddForeignKey
ALTER TABLE "PayoutAccount" ADD CONSTRAINT "PayoutAccount_therapistId_fkey" FOREIGN KEY ("therapistId") REFERENCES "Therapist"("id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "PayoutRequest" ADD CONSTRAINT "PayoutRequest_therapistId_fkey" FOREIGN KEY ("therapistId") REFERENCES "Therapist"("id") ON DELETE CASCADE ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "PayoutRequest" ADD CONSTRAINT "PayoutRequest_accountId_fkey" FOREIGN KEY ("accountId") REFERENCES "PayoutAccount"("id") ON DELETE NO ACTION ON UPDATE CASCADE;

-- One active account per therapist, type and number.
CREATE UNIQUE INDEX "PayoutAccount_active_number_key"
  ON "PayoutAccount" ("therapistId", "type", "number")
  WHERE "deletedAt" IS NULL;

-- The number behind "PO-0419".
CREATE SEQUENCE "payout_reference_seq" START 1;
