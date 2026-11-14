-- One row per SMS attempt (never the code or the text). "idempotencyKey" is
-- unique so a retried or raced send finds the first row instead of sending twice.
CREATE TABLE "SmsMessage" (
    "id" TEXT NOT NULL,
    "userId" TEXT,
    "phoneE164" TEXT NOT NULL,
    "purpose" TEXT NOT NULL,
    "provider" TEXT NOT NULL,
    "status" TEXT NOT NULL,
    "providerCode" TEXT,
    "error" TEXT,
    "segments" INTEGER NOT NULL DEFAULT 0,
    "costNpr" DOUBLE PRECISION NOT NULL DEFAULT 0,
    "ipHash" TEXT,
    "idempotencyKey" TEXT NOT NULL,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "SmsMessage_pkey" PRIMARY KEY ("id")
);

CREATE UNIQUE INDEX "SmsMessage_idempotencyKey_key" ON "SmsMessage"("idempotencyKey");

CREATE INDEX "SmsMessage_createdAt_idx" ON "SmsMessage"("createdAt");

CREATE INDEX "SmsMessage_phoneE164_createdAt_idx" ON "SmsMessage"("phoneE164", "createdAt");
