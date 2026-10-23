-- A visit can be started and ended by its therapist, like a shift: the visit
-- runs for as long as the work takes, not for the booked slot length.
--
-- All four columns are nullable on purpose. Every existing session predates the
-- timer and cannot be given a truthful start or end instant, so it keeps null
-- and reads as "not timed" rather than as a zero-minute visit.
ALTER TABLE "Session" ADD COLUMN "startedAt" TIMESTAMP(3),
ADD COLUMN "endedAt" TIMESTAMP(3),
ADD COLUMN "durationMinutes" INTEGER,
ADD COLUMN "plannedMinutes" INTEGER;
