-- Progress report cards: what a report is, whether the patient may see it, and
-- the original name and size of its file.
ALTER TABLE "Report" ADD COLUMN "kind" TEXT NOT NULL DEFAULT 'FILE';
ALTER TABLE "Report" ADD COLUMN "sharedWithPatient" BOOLEAN NOT NULL DEFAULT true;
ALTER TABLE "Report" ADD COLUMN "fileName" TEXT;
ALTER TABLE "Report" ADD COLUMN "fileSize" INTEGER;
