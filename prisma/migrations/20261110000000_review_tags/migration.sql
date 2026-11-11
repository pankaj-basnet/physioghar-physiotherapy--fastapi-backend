-- Quick tags, a name-visibility switch and an edit stamp on a review. Existing
-- reviews keep working: no tags, shown as "Verified patient", never edited.
ALTER TABLE "Review" ADD COLUMN "tags" TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
ADD COLUMN "showName" BOOLEAN NOT NULL DEFAULT false,
ADD COLUMN "editedAt" TIMESTAMP(3);
