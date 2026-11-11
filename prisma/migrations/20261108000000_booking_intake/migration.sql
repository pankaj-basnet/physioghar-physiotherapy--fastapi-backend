-- What the patient tells us while booking: a prescription, and who the visit is
-- for when it is not the account holder. All nullable: existing rows have none.
ALTER TABLE "Session" ADD COLUMN "prescriptionUrl" TEXT;
ALTER TABLE "Session" ADD COLUMN "prescriptionFileName" TEXT;
ALTER TABLE "Session" ADD COLUMN "careRecipientName" TEXT;
ALTER TABLE "Session" ADD COLUMN "careRecipientPhone" TEXT;
