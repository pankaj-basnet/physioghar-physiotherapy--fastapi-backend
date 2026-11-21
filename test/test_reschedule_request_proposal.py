"""The slot a therapist proposes is stored after the "|" in the session notes."""

from app.services.session import _request_proposal, _request_reason


def test_reason_and_proposal_split():
    notes = "Family emergency|2026-11-25 15:00"
    assert _request_reason(notes) == "Family emergency"
    assert _request_proposal(notes) == ("2026-11-25", "15:00")


def test_date_only_proposal():
    assert _request_proposal("Out of town|2026-11-25") == ("2026-11-25", "")


def test_no_proposal():
    for notes in (None, "", "Decline requested.", "Decline requested.|", "reason|not a date"):
        assert _request_proposal(notes) == ("", "")
