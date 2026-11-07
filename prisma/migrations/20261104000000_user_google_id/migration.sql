-- Google Sign-In links an account to the Google subject id ("sub"), not just
-- the email, so a different Google account carrying the same address cannot
-- take over an already-linked user. Nullable: password/OTP-only users have none.
ALTER TABLE "User" ADD COLUMN "googleId" TEXT;

CREATE UNIQUE INDEX "User_googleId_key" ON "User"("googleId");
