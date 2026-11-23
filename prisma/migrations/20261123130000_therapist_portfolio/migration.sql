-- SCRUM-150: bio, specialties, languages, certifications, work photos, document slots.
ALTER TABLE "Therapist" ADD COLUMN "headline" TEXT;
ALTER TABLE "Therapist" ADD COLUMN "specialties" TEXT[] DEFAULT ARRAY[]::TEXT[];
ALTER TABLE "Therapist" ADD COLUMN "languages" TEXT[] DEFAULT ARRAY[]::TEXT[];
ALTER TABLE "Therapist" ADD COLUMN "workPhotoConsentAt" TIMESTAMP(3);

-- Keep what every therapist has: their single specialty becomes the first (and
-- only) entry. The value is copied as it is; nothing is renamed, so packages and
-- listings that match on `specialty` keep matching.
UPDATE "Therapist" SET "specialties" = ARRAY["specialty"] WHERE btrim("specialty") <> '';

ALTER TABLE "Verification" ADD COLUMN "slot" TEXT;
ALTER TABLE "Verification" ADD COLUMN "supersededAt" TIMESTAMP(3);

-- Same reading as therapist_requirements.slot_for_type.
UPDATE "Verification" SET "slot" = CASE
    WHEN regexp_replace(lower(btrim("documentType")), '\s+', ' ', 'g')
        IN ('certification', 'certificate', 'degree certificate', 'educational certificate')
        THEN 'EDUCATION_CERT'
    WHEN lower("documentType") LIKE '%experience%' THEN 'EXPERIENCE_CERT'
    WHEN lower("documentType") LIKE '%citizen%'
        OR lower("documentType") LIKE '%id proof%'
        OR lower("documentType") LIKE '%government id%'
        OR lower("documentType") LIKE '%national id%'
        THEN 'CITIZENSHIP_ID'
    WHEN lower("documentType") LIKE '%nmc%' OR lower("documentType") LIKE '%licen%' THEN 'NMC_LICENSE'
    ELSE NULL
END
WHERE "slot" IS NULL;

CREATE INDEX "Verification_therapistId_slot_idx" ON "Verification"("therapistId", "slot");

CREATE TABLE "TherapistCertification" (
    "id" TEXT NOT NULL,
    "therapistId" TEXT NOT NULL,
    "title" TEXT NOT NULL,
    "issuer" TEXT NOT NULL,
    "year" INTEGER,
    "fileUrl" TEXT,
    "fileName" TEXT,
    "fileSize" INTEGER,
    "showOnPublicProfile" BOOLEAN NOT NULL DEFAULT true,
    "status" TEXT NOT NULL DEFAULT 'Pending review',
    "note" TEXT,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
    "updatedAt" TIMESTAMP(3) NOT NULL,

    CONSTRAINT "TherapistCertification_pkey" PRIMARY KEY ("id")
);

CREATE INDEX "TherapistCertification_therapistId_idx" ON "TherapistCertification"("therapistId");

CREATE TABLE "TherapistWorkPhoto" (
    "id" TEXT NOT NULL,
    "therapistId" TEXT NOT NULL,
    "url" TEXT NOT NULL,
    "position" INTEGER NOT NULL DEFAULT 0,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "TherapistWorkPhoto_pkey" PRIMARY KEY ("id")
);

CREATE INDEX "TherapistWorkPhoto_therapistId_idx" ON "TherapistWorkPhoto"("therapistId");

ALTER TABLE "TherapistCertification" ADD CONSTRAINT "TherapistCertification_therapistId_fkey" FOREIGN KEY ("therapistId") REFERENCES "Therapist"("id") ON DELETE CASCADE ON UPDATE CASCADE;
ALTER TABLE "TherapistWorkPhoto" ADD CONSTRAINT "TherapistWorkPhoto_therapistId_fkey" FOREIGN KEY ("therapistId") REFERENCES "Therapist"("id") ON DELETE CASCADE ON UPDATE CASCADE;
