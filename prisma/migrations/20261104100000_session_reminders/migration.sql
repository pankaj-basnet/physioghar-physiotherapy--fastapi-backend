-- One row per reminder claimed for a visit slot; the unique key is what stops a
-- reminder going out twice.
CREATE TABLE "SessionReminder" (
    "id" TEXT NOT NULL,
    "sessionId" TEXT NOT NULL,
    "kind" TEXT NOT NULL,
    "slotKey" TEXT NOT NULL,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "SessionReminder_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE INDEX "SessionReminder_createdAt_idx" ON "SessionReminder"("createdAt");

-- CreateIndex
CREATE UNIQUE INDEX "SessionReminder_sessionId_kind_slotKey_key" ON "SessionReminder"("sessionId", "kind", "slotKey");

-- AddForeignKey
ALTER TABLE "SessionReminder" ADD CONSTRAINT "SessionReminder_sessionId_fkey" FOREIGN KEY ("sessionId") REFERENCES "Session"("id") ON DELETE CASCADE ON UPDATE CASCADE;
