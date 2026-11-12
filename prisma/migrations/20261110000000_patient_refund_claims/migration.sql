-- Patients can claim refunds themselves: two more reasons, what they told us,
-- and where they want the money. All nullable: existing rows have none.
ALTER TYPE "RefundReason" ADD VALUE 'WRONG_AMOUNT';
ALTER TYPE "RefundReason" ADD VALUE 'OTHER';

ALTER TABLE "Refund" ADD COLUMN "patientNote" TEXT;
ALTER TABLE "Refund" ADD COLUMN "evidenceUrl" TEXT;
ALTER TABLE "Refund" ADD COLUMN "expectedAmount" DECIMAL(12,2);
ALTER TABLE "Refund" ADD COLUMN "refundMethod" TEXT;
ALTER TABLE "Refund" ADD COLUMN "refundWalletMobile" TEXT;
ALTER TABLE "Refund" ADD COLUMN "refundBankName" TEXT;
ALTER TABLE "Refund" ADD COLUMN "refundAccountName" TEXT;
ALTER TABLE "Refund" ADD COLUMN "refundAccountNumber" TEXT;

-- Why a patient called a visit off.
ALTER TABLE "Session" ADD COLUMN "cancellationReason" TEXT;
