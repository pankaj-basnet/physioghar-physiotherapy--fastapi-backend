-- AlterTable
ALTER TABLE "Session" ADD COLUMN     "healthCondition" TEXT;

-- AlterTable
ALTER TABLE "User" ADD COLUMN     "dob" TIMESTAMP(3),
ADD COLUMN     "gender" TEXT;
