from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import pytest
from app.services.therapist_credits import (
    award_monthly_session_goal,
    award_session_credit,
    get_therapist_credit_summary,
    reverse_session_credits,
)



@pytest.mark.asyncio
async def test_award_session_credit_uses_session_idempotency_key():
    db = SimpleNamespace(
        setting=SimpleNamespace(
            find_unique=AsyncMock(return_value=None)
        ),
        therapist=SimpleNamespace(
            find_unique=AsyncMock(
                return_value=SimpleNamespace(userId="therapist-user-1")
            )
        ),
    )
    session = SimpleNamespace(
        id="session-1",
        therapistId="therapist-1",
    )

    with patch(
        "app.services.therapist_credits.grant",
        new_callable=AsyncMock,
        return_value="created-transaction",
    ) as grant_mock:
        result = await award_session_credit(db, session)

    assert result == "created-transaction"
    grant_mock.assert_awaited_once()

    kwargs = grant_mock.await_args.kwargs
    assert kwargs["delta"] == 10
    assert kwargs["type"] == "SESSION_CREDIT"
    assert kwargs["status"] == "PENDING"
    assert kwargs["idempotency_key"] == "session-credit:session-1"

from unittest.mock import AsyncMock, patch

from app.services.session_lifecycle import after_status_change


@pytest.mark.asyncio
async def test_completed_session_calls_award_session_credit():
    session = SimpleNamespace(
        id="session-1",
        therapistId="therapist-1",
        patientId="patient-1",
        packagePurchaseId=None,
    )

    db = SimpleNamespace(
        session=SimpleNamespace(
            find_unique=AsyncMock(return_value=session)
        )
    )

    with (
        patch(
            "app.services.therapist_credits.award_session_credit",
            new_callable=AsyncMock,
        ) as award_mock,
        patch(
            "app.services.therapist_credits.award_monthly_session_goal",
            new_callable=AsyncMock,
        ) as goal_mock,
        patch(
            "app.services.session_lifecycle.settle_on_session_status",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "app.services.rewards.award_milestone",
            new_callable=AsyncMock,
        ),
        patch(
            "app.services.points.award_referral_for_session",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch(
            "app.services.points.announce_awards",
            new_callable=AsyncMock,
        ),
    ):
        await after_status_change(db, "session-1", "COMPLETED")

    award_mock.assert_awaited_once_with(db, session)
    goal_mock.assert_awaited_once_with(db, session)


@pytest.mark.asyncio
async def test_monthly_goal_awards_credit_once():
    goal = SimpleNamespace(
        id="goal-1",
        status="ACHIEVED",
    )

    db = SimpleNamespace(
        setting=SimpleNamespace(
            find_unique=AsyncMock(return_value=None)
        ),
        session=SimpleNamespace(
            count=AsyncMock(return_value=20)
        ),
        therapistcreditgoal=SimpleNamespace(
            find_first=AsyncMock(return_value=goal),
            update_many=AsyncMock(return_value=1),
            create=AsyncMock(),
        ),
        therapist=SimpleNamespace(
            find_unique=AsyncMock(
                return_value=SimpleNamespace(userId="therapist-user-1")
            )
        ),
    )

    session = SimpleNamespace(
        therapistId="therapist-1",
    )

    with patch(
        "app.services.therapist_credits.grant",
        new_callable=AsyncMock,
        return_value="goal-transaction",
    ) as grant_mock:
        result = await award_monthly_session_goal(db, session)

    assert result == "goal-transaction"

    kwargs = grant_mock.await_args.kwargs
    assert kwargs["delta"] == 500
    assert kwargs["type"] == "GOAL_CREDIT"
    assert kwargs["status"] == "PENDING"
    assert kwargs["idempotency_key"] == "goal-credit:goal-1"


@pytest.mark.asyncio
async def test_monthly_goal_does_not_award_before_target():
    db = SimpleNamespace(
        setting=SimpleNamespace(
            find_unique=AsyncMock(return_value=None)
        ),
        session=SimpleNamespace(
            count=AsyncMock(return_value=19)
        ),
        therapistcreditgoal=SimpleNamespace(
            find_first=AsyncMock(
                return_value=SimpleNamespace(
                    id="goal-1",
                    status="ACTIVE",
                )
            ),
            update_many=AsyncMock(return_value=1),
            create=AsyncMock(),
        ),
    )

    session = SimpleNamespace(
        therapistId="therapist-1",
    )

    with patch(
        "app.services.therapist_credits.grant",
        new_callable=AsyncMock,
    ) as grant_mock:
        result = await award_monthly_session_goal(db, session)

    assert result is None
    grant_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_reverse_session_credits_marks_row_reversed():
    db = SimpleNamespace(
        pointtransaction=SimpleNamespace(
            find_many=AsyncMock(
                return_value=[SimpleNamespace(id="credit-1")]
            ),
            update_many=AsyncMock(return_value=1),
        )
    )

    result = await reverse_session_credits(db, "session-1")

    assert result == 1


@pytest.mark.asyncio
async def test_reverse_session_credits_is_idempotent():
    db = SimpleNamespace(
        pointtransaction=SimpleNamespace(
            find_many=AsyncMock(return_value=[]),
            update_many=AsyncMock(return_value=0),
        )
    )

    result = await reverse_session_credits(db, "session-1")

    assert result == 0


@pytest.mark.asyncio
async def test_get_therapist_credit_summary():
    goal = SimpleNamespace(
        target=20,
        currentCount=14,
        creditAmount=500,
        status="ACTIVE",
        periodStart=SimpleNamespace(),
        periodEnd=SimpleNamespace(),
        achievedAt=None,
    )

    db = SimpleNamespace(
        therapist=SimpleNamespace(
            find_unique=AsyncMock(
                return_value=SimpleNamespace(id="therapist-1")
            )
        ),
        pointtransaction=SimpleNamespace(
            find_many=AsyncMock(
                return_value=[
                    SimpleNamespace(
                        delta=10,
                        type="SESSION_CREDIT",
                        status="PENDING",
                    ),
                    SimpleNamespace(
                        delta=500,
                        type="GOAL_CREDIT",
                        status="AVAILABLE",
                    ),
                ]
            )
        ),
        therapistcreditgoal=SimpleNamespace(
            find_first=AsyncMock(return_value=goal)
        ),
    )

    with patch(
        "app.services.points.get_balance",
        new_callable=AsyncMock,
        return_value={"balance": 510, "pending": 10},
    ):
        result = await get_therapist_credit_summary(db, "therapist-user-1")

    assert result["balance"] == 510
    assert result["pending"] == 10
    assert result["sessionCredits"] == 10
    assert result["goalCredits"] == 500
    assert result["monthlyGoal"]["target"] == 20
    assert result["monthlyGoal"]["currentCount"] == 14