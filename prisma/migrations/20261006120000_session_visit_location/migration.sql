-- A home visit can carry the pinned point and a landmark note, so the
-- therapist can navigate to it instead of searching for a typed address.
ALTER TABLE "Session" ADD COLUMN "latitude" DOUBLE PRECISION,
ADD COLUMN "longitude" DOUBLE PRECISION,
ADD COLUMN "landmark" TEXT;
