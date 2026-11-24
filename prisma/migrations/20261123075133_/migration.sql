-- AlterEnum
ALTER TYPE "SessionType" ADD VALUE 'BOTH';

-- AlterTable
ALTER TABLE "CartItem" ALTER COLUMN "rentalDays" DROP NOT NULL,
ALTER COLUMN "rentalDays" DROP DEFAULT;

-- AlterTable
ALTER TABLE "User" ADD COLUMN     "address" TEXT;
