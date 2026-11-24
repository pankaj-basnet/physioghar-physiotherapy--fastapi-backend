from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class PointBalanceResponse(BaseModel):
    """What the rewards screen shows above the fold."""

    balance: int
    pending: int
    earned: int
    used: int
    referred: int

    # Rs equivalent, so the client does not hardcode the rate.
    pointToNpr: float


class PointTransactionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    delta: int
    type: str
    status: str
    reason: str | None = None
    refType: str | None = None
    refId: str | None = None
    expiresAt: datetime | None = None
    createdAt: datetime


class PointTransactionListResponse(BaseModel):
    transactions: list[PointTransactionResponse]
    total: int


class TherapistMonthlyGoalResponse(BaseModel):
    target: int
    currentCount: int
    creditAmount: int
    status: str
    periodStart: datetime
    periodEnd: datetime
    achievedAt: datetime | None = None


class TherapistCreditSummaryResponse(BaseModel):
    balance: int
    pending: int
    sessionCredits: int
    goalCredits: int
    monthlyGoal: TherapistMonthlyGoalResponse | None = None


class ReferralEntry(BaseModel):
    """One row of the referral history list."""

    id: str
    name: str

    # JOINED -> PENDING (reward held) -> REWARDED, or REVERSED. APPLIED: a
    # referred therapist still awaiting approval. VERIFIED: the referred
    # therapist is approved (reward held, or none to pay); it becomes REWARDED
    # when the hold ends. INACTIVE: the referred account was suspended or
    # rejected before any reward.
    state: str
    # Points earned (or held) for this referral.
    points: int | None = None
    # No longer set: therapist referrals pay points too. Kept for old clients.
    amount: float | None = None
    # The referred user's role, PATIENT or THERAPIST.
    role: str | None = None
    joinedAt: datetime | None = None


class ReferralCodeCheck(BaseModel):
    """Live check of a referral code on the signup form."""

    valid: bool
    #: NOT_FOUND, INACTIVE_REFERRER or ROLE_NOT_ALLOWED when not valid.
    reason: str | None = None
    #: "Asha R." -- never the full name of a stranger's account.
    referrerName: str | None = None
    referrerRole: str | None = None
    #: What the new user gets: Rs off their first visit, or nothing (null).
    benefitAmount: int | None = None
    benefit: str | None = None


class ReferralSummaryResponse(BaseModel):
    code: str
    link: str

    # The headline rate for *this* viewer's role -- a therapist earns more for
    # bringing another therapist than a patient earns for bringing a friend.
    # Kept for old clients; points for a patient, rupees for a therapist.
    awardPoints: int

    # Always POINTS now: a therapist redeems points into earnings at
    # `redemptionLevels`. Kept so older clients can still branch on it.
    rewardType: str = "POINTS"
    # Every rate this viewer can earn, by the referred user's role, e.g.
    # {"PATIENT": 500, "THERAPIST": 1000} for a therapist.
    awards: dict[str, int] = {}
    # Rupees off a referred patient's first visit (`refereeDiscountNpr`), so
    # the invite screen never hardcodes the figure.
    refereeDiscount: int = 0
    # A therapist's points-to-earnings levels; empty for a patient.
    redemptionLevels: list[dict] = []

    # "TOTAL EARNED" on the design: everything this user has been granted for
    # referrals, held and available alike (points, or rupees for a therapist).
    totalEarned: int = 0

    # Ready-to-send invite text (admin-editable in the points config).
    shareMessage: str = ""

    referrals: list[ReferralEntry]


class PointGrantRequest(BaseModel):
    """Admin grant. Bulk by design -- festival bonuses go to many at once."""

    userIds: list[str] = Field(min_length=1, max_length=1000)
    amount: int = Field(ge=-100000, le=100000)
    reason: str = Field(min_length=1, max_length=200)
    expiresAt: datetime | None = None


class PointGrantResponse(BaseModel):
    granted: int
    skipped: int


class PointsConfig(BaseModel):
    pointToNpr: float | None = Field(default=None, gt=0, le=1000)
    referralAwardPoints: int | None = Field(default=None, ge=0, le=100000)
    holdDays: int | None = Field(default=None, ge=0, le=365)
    expiryDays: int | None = Field(default=None, ge=0, le=3650)
    maxRewardedReferralsPerMonth: int | None = Field(default=None, ge=0, le=10000)
    maxRewardedReferralsLifetime: int | None = Field(default=None, ge=0, le=100000)
    maxRedemptionFractionOfFee: float | None = Field(default=None, gt=0, le=1)
    # Referral tiers: points for a patient referrer, rupees for a therapist.
    referralAwardPatientReferrer: int | None = Field(default=None, ge=0, le=100000)
    referralAwardTherapistRefersTherapist: int | None = Field(default=None, ge=0, le=100000)
    referralAwardTherapistRefersPatient: int | None = Field(default=None, ge=0, le=100000)
    refereeDiscountNpr: int | None = Field(default=None, ge=0, le=100000)
    referralShareMessagePatient: str | None = Field(default=None, max_length=500)
    referralShareMessageTherapist: str | None = Field(default=None, max_length=500)
    
    therapistSessionCredit: int | None = Field(default=None,ge=0,le=100000,)
    therapistSessionGoalTarget: int | None = Field(default=None,gt=0,le=100000,)
    therapistSessionGoalCredit: int | None = Field(default=None,ge=0,le=100000,)
    # Therapists redeem exactly `points` for `rupees` into earnings.
    therapistRedemptionLevels: list["RedemptionLevelConfig"] | None = Field(
        default=None, max_length=20
    )

    @model_validator(mode="after")
    def _check_levels(self):
        levels = self.therapistRedemptionLevels
        if levels is not None:
            points = [level.points for level in levels]
            if len(points) != len(set(points)):
                raise ValueError("Two redemption levels need the same points.")
        return self


class RedemptionLevelConfig(BaseModel):
    points: int = Field(gt=0, le=10_000_000)
    rupees: int = Field(gt=0, le=1_000_000)


class RedemptionLevel(BaseModel):
    points: int
    rupees: int
    #: The therapist holds enough points for this level right now.
    affordable: bool = False


class RedemptionOptionsResponse(BaseModel):
    balance: int
    levels: list[RedemptionLevel]


class RedeemEarningsRequest(BaseModel):
    points: int = Field(gt=0, le=10_000_000)


class RedeemEarningsResponse(BaseModel):
    points: int
    rupees: int
    #: Points left after redeeming.
    balance: int
    bonusId: str


class ApplyPointsRequest(BaseModel):
    points: int = Field(ge=1, le=1000000)


class ApplyPointsResponse(BaseModel):
    pointsApplied: int
    discountAmount: float

    # The therapist is still paid the full fee -- the platform funds the
    # discount. Returned so the client can show both figures honestly.
    sessionFee: float
    payable: float


class RewardCatalogItem(BaseModel):
    id: str = Field(min_length=1, max_length=40)
    title: str = Field(min_length=1, max_length=120)
    subtitle: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=500)
    category: Literal["DISCOUNTS", "SESSIONS", "SHOP"]
    scope: Literal["SESSION", "PACKAGE", "SHOP"]
    kind: Literal["AMOUNT", "PERCENT", "FREE_SESSION"]
    value: int = Field(ge=0)
    points: int = Field(gt=0)
    validDays: int = Field(default=30, gt=0)
    codePrefix: str = Field(default="PG", min_length=1, max_length=10)
    enabled: bool = True


class RewardCatalogPayload(BaseModel):
    rewards: list[RewardCatalogItem]

    @model_validator(mode="after")
    def _check_rewards(self):
        # Vouchers and redemptions refer to a reward by id, so two rewards with
        # one id would make redeeming ambiguous.
        ids = [item.id for item in self.rewards]
        if len(ids) != len(set(ids)):
            raise ValueError("Two rewards have the same id.")
        for item in self.rewards:
            if item.kind == "PERCENT" and not 1 <= item.value <= 100:
                raise ValueError(f"{item.id}: a percentage discount must be from 1 to 100.")
            if item.kind == "AMOUNT" and item.value <= 0:
                raise ValueError(f"{item.id}: an amount discount must be above 0.")
        return self


# PointsConfig names RedemptionLevelConfig before it is defined.
PointsConfig.model_rebuild()
