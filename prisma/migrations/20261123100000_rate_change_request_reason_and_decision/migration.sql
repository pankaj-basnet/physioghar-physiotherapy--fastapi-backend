-- Rate change requests: a reason chip with optional details, who decided and
-- when, and at most one open request per therapist.
ALTER TABLE "RateChangeRequest"
  ADD COLUMN "reasonCode" TEXT,
  ADD COLUMN "details"    TEXT,
  ADD COLUMN "decidedAt"  TIMESTAMP(3),
  ADD COLUMN "decidedBy"  TEXT;

-- Requests could stack before this rule. Keep the newest open request of each
-- therapist and close the older ones so the unique index below can be built.
UPDATE "RateChangeRequest" AS r
SET "status"     = 'REJECTED',
    "adminNotes" = 'Replaced by a newer request',
    "decidedAt"  = CURRENT_TIMESTAMP
WHERE r."status" = 'PENDING'
  AND r."id" <> (
    SELECT s."id"
    FROM "RateChangeRequest" AS s
    WHERE s."therapistId" = r."therapistId" AND s."status" = 'PENDING'
    ORDER BY s."createdAt" DESC, s."id" DESC
    LIMIT 1
  );

-- Prisma cannot express a partial unique index; schema.prisma documents it.
CREATE UNIQUE INDEX "RateChangeRequest_one_pending_key"
  ON "RateChangeRequest"("therapistId") WHERE "status" = 'PENDING';
