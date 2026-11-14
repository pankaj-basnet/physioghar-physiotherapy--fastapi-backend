-- One code per target, purpose and cooldown window: a unique claim key taken at
-- creation lets exactly one of several concurrent requests issue the code.
ALTER TABLE "PhoneOtp" ADD COLUMN "claimKey" TEXT;

CREATE UNIQUE INDEX "PhoneOtp_claimKey_key" ON "PhoneOtp"("claimKey");

ALTER TABLE "EmailVerification" ADD COLUMN "claimKey" TEXT;

CREATE UNIQUE INDEX "EmailVerification_claimKey_key" ON "EmailVerification"("claimKey");
