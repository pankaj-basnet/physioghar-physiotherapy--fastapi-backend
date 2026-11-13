-- Refunds are paid by hand: who is paying, how it went, and the proof.
ALTER TABLE "RefundTransaction" ADD COLUMN "claimedBy" TEXT;
ALTER TABLE "RefundTransaction" ADD COLUMN "claimedAt" TIMESTAMP(3);
ALTER TABLE "RefundTransaction" ADD COLUMN "paidVia" TEXT;
ALTER TABLE "RefundTransaction" ADD COLUMN "paidAt" TIMESTAMP(3);
ALTER TABLE "RefundTransaction" ADD COLUMN "proofUrl" TEXT;
ALTER TABLE "RefundTransaction" ADD COLUMN "adminNote" TEXT;
ALTER TABLE "RefundTransaction" ADD COLUMN "payeeNameConfirmed" BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE "RefundTransaction" ADD COLUMN "destinationMethod" TEXT;
ALTER TABLE "RefundTransaction" ADD COLUMN "destinationMobile" TEXT;
ALTER TABLE "RefundTransaction" ADD COLUMN "destinationName" TEXT;
ALTER TABLE "RefundTransaction" ADD COLUMN "overdueAlertedAt" TIMESTAMP(3);

-- One payment reference can only record one refund.
CREATE UNIQUE INDEX "RefundTransaction_paidVia_providerRefundId_key"
  ON "RefundTransaction"("paidVia", "providerRefundId");

-- Who cancelled a visit decides how much of it is refunded.
ALTER TABLE "Session" ADD COLUMN "cancelledBy" TEXT;
ALTER TABLE "Session" ADD COLUMN "cancelledAt" TIMESTAMP(3);
