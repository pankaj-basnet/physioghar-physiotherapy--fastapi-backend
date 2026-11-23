-- Where I work: a therapist's work mode, and clinics a therapist owns.

-- CreateEnum
CREATE TYPE "WorkMode" AS ENUM ('HOME_VISIT', 'CLINIC', 'BOTH');

-- CreateEnum
CREATE TYPE "ClinicReviewStatus" AS ENUM ('PENDING', 'APPROVED', 'REJECTED');

-- AlterTable
ALTER TABLE "Therapist" ADD COLUMN "workMode" "WorkMode" NOT NULL DEFAULT 'HOME_VISIT';

-- Directory-only therapists are visited at their clinic.
UPDATE "Therapist" SET "workMode" = 'CLINIC' WHERE "listingType" = 'INFO_ONLY';

-- AlterTable
ALTER TABLE "Clinic" ADD COLUMN "ownerTherapistId" TEXT,
ADD COLUMN "facilities" TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
ADD COLUMN "isActive" BOOLEAN NOT NULL DEFAULT true,
ADD COLUMN "reviewStatus" "ClinicReviewStatus" NOT NULL DEFAULT 'APPROVED',
ADD COLUMN "reviewNote" TEXT;

-- CreateTable
CREATE TABLE "ClinicPhoto" (
    "id" TEXT NOT NULL,
    "clinicId" TEXT NOT NULL,
    "caption" TEXT NOT NULL DEFAULT 'OTHER',
    "url" TEXT NOT NULL,
    "sortOrder" INTEGER NOT NULL DEFAULT 0,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "ClinicPhoto_pkey" PRIMARY KEY ("id")
);

-- CreateIndex
CREATE INDEX "Clinic_ownerTherapistId_idx" ON "Clinic"("ownerTherapistId");

-- CreateIndex
CREATE INDEX "Clinic_reviewStatus_idx" ON "Clinic"("reviewStatus");

-- CreateIndex
CREATE INDEX "ClinicPhoto_clinicId_idx" ON "ClinicPhoto"("clinicId");

-- AddForeignKey
ALTER TABLE "Clinic" ADD CONSTRAINT "Clinic_ownerTherapistId_fkey" FOREIGN KEY ("ownerTherapistId") REFERENCES "Therapist"("id") ON DELETE SET NULL ON UPDATE CASCADE;

-- AddForeignKey
ALTER TABLE "ClinicPhoto" ADD CONSTRAINT "ClinicPhoto_clinicId_fkey" FOREIGN KEY ("clinicId") REFERENCES "Clinic"("id") ON DELETE CASCADE ON UPDATE CASCADE;
