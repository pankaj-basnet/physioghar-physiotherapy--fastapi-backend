-- Admin-managed patient consent form (published versions) and the signed records.
CREATE TABLE "ConsentFormVersion" (
    "id" TEXT NOT NULL,
    "version" INTEGER NOT NULL,
    "content" TEXT NOT NULL,
    "publishedById" TEXT,
    "publishedAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "ConsentFormVersion_pkey" PRIMARY KEY ("id")
);

CREATE UNIQUE INDEX "ConsentFormVersion_version_key" ON "ConsentFormVersion"("version");

CREATE TABLE "PatientConsent" (
    "id" TEXT NOT NULL,
    "userId" TEXT NOT NULL,
    "familyMemberId" TEXT,
    "subjectName" TEXT NOT NULL,
    "onBehalf" BOOLEAN NOT NULL DEFAULT false,
    "formVersionId" TEXT NOT NULL,
    "signedName" TEXT NOT NULL,
    "acceptedItems" TEXT[],
    "locale" TEXT NOT NULL DEFAULT 'en',
    "ipAddress" TEXT,
    "userAgent" TEXT,
    "createdAt" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT "PatientConsent_pkey" PRIMARY KEY ("id")
);

CREATE INDEX "PatientConsent_userId_formVersionId_idx" ON "PatientConsent"("userId", "formVersionId");
CREATE INDEX "PatientConsent_formVersionId_idx" ON "PatientConsent"("formVersionId");
CREATE INDEX "PatientConsent_familyMemberId_idx" ON "PatientConsent"("familyMemberId");

ALTER TABLE "PatientConsent" ADD CONSTRAINT "PatientConsent_userId_fkey" FOREIGN KEY ("userId") REFERENCES "User"("id") ON DELETE CASCADE ON UPDATE CASCADE;
ALTER TABLE "PatientConsent" ADD CONSTRAINT "PatientConsent_familyMemberId_fkey" FOREIGN KEY ("familyMemberId") REFERENCES "FamilyMember"("id") ON DELETE SET NULL ON UPDATE CASCADE;
ALTER TABLE "PatientConsent" ADD CONSTRAINT "PatientConsent_formVersionId_fkey" FOREIGN KEY ("formVersionId") REFERENCES "ConsentFormVersion"("id") ON DELETE RESTRICT ON UPDATE CASCADE;
