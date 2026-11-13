-- Payout history must survive its therapist: deleting her (or the user behind
-- her) is refused while any payout request or saved account still points at her.
-- The API checks first and answers 409; this is the backstop.

-- DropForeignKey
ALTER TABLE "PayoutAccount" DROP CONSTRAINT "PayoutAccount_therapistId_fkey";

-- DropForeignKey
ALTER TABLE "PayoutRequest" DROP CONSTRAINT "PayoutRequest_therapistId_fkey";

-- AddForeignKey
ALTER TABLE "PayoutAccount" ADD CONSTRAINT "PayoutAccount_therapistId_fkey" FOREIGN KEY ("therapistId") REFERENCES "Therapist"("id") ON DELETE RESTRICT ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "PayoutRequest" ADD CONSTRAINT "PayoutRequest_therapistId_fkey" FOREIGN KEY ("therapistId") REFERENCES "Therapist"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
