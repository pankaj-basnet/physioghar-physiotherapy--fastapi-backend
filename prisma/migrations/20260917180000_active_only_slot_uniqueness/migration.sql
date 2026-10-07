-- The slot uniqueness constraint has to mean what the application means by it.
--
-- `Session_therapistId_date_time_key` was a plain UNIQUE over
-- (therapistId, date, time) regardless of status, while `is_slot_booked()`
-- treats a slot as taken only when an active session holds it — SCHEDULED or
-- IN_PROGRESS. The two disagreed, and the database won:
--
--   * Cancel a session and its slot became unbookable forever. The service
--     said the slot was free, the INSERT hit the constraint, and the patient
--     got a 500. Verified on a live server: cancel, rebook, 500.
--   * PENDING_HOLD made that routine rather than rare. A gateway booking is
--     created as a hold and swept to CANCELLED when the payment is abandoned,
--     so every abandoned checkout would permanently destroy one slot on that
--     therapist's calendar.
--
-- A partial index says the real rule: at most one *active* session per
-- therapist, date and time. Cancelled and completed history stays, holds do
-- not lock anything (they are not a booking until the money settles), and the
-- race between `is_slot_booked` and the INSERT is still lost safely — the
-- loser now gets a 409 instead of a 500.
--
-- NOTE FOR SCHEMA CHANGES: Prisma cannot express a partial index, so
-- `schema.prisma` deliberately carries no `@@unique([therapistId, date, time])`
-- on Session. `prisma migrate dev` will report drift and offer to drop this
-- index. Do not accept that — keep the index and the comment in schema.prisma
-- that points here.

DROP INDEX IF EXISTS "Session_therapistId_date_time_key";

CREATE UNIQUE INDEX IF NOT EXISTS "Session_therapistId_date_time_active_key"
  ON "Session" ("therapistId", "date", "time")
  WHERE "status" IN ('SCHEDULED', 'IN_PROGRESS');
