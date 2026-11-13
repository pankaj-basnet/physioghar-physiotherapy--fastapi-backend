-- Which therapist specialties may deliver a package. Empty = any therapist.
ALTER TABLE "Package" ADD COLUMN "specialties" TEXT[] DEFAULT ARRAY[]::TEXT[];
