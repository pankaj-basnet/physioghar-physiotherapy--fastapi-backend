from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from prisma.errors import UniqueViolationError

from app.services.payout_accounts import (
    account_label,
    mask_number,
    normalize_account,
    normalize_bank_number,
    normalize_mobile,
)

PATH = "/api/v1/therapist/payout-accounts"
CREATED = datetime(2026, 11, 2, 8, 0, tzinfo=UTC)

DEVANAGARI = str.maketrans("0123456789", "०१२३४५६७८९")
ARABIC_INDIC = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")
FULLWIDTH = str.maketrans("0123456789", "０１２３４５６７８９")
NON_ASCII_DIGITS = [DEVANAGARI, ARABIC_INDIC, FULLWIDTH]


def account_row(**overrides):
    row = {
        "id": "acc-1",
        "therapistId": "therapist-1",
        "type": "ESEWA",
        "number": "9841234210",
        "bankName": None,
        "deletedAt": None,
        "createdAt": CREATED,
    }
    return SimpleNamespace(**{**row, **overrides})


class TestNormalizeMobile:
    @pytest.mark.parametrize(
        "raw",
        [
            "9841234210",
            "984 123 4210",
            "984-123-4210",
            "+977 984-123-4210",
            "+9779841234210",
            "9779841234210",
            "009779841234210",
            " 9841234210 ",
        ],
    )
    def test_accepts_the_written_forms(self, raw):
        assert normalize_mobile(raw) == "9841234210"

    @pytest.mark.parametrize("prefix", ["96", "97", "98"])
    def test_the_three_mobile_prefixes(self, prefix):
        assert normalize_mobile(f"{prefix}12345678") == f"{prefix}12345678"

    @pytest.mark.parametrize(
        "raw",
        ["9541234210", "984123421", "98412342100", "abcdefghij", "", "0141234567", "+9779841234", "98412 34210 9"],
    )
    def test_rejects_the_rest(self, raw):
        with pytest.raises(ValueError):
            normalize_mobile(raw)

    def test_the_error_never_repeats_the_number(self):
        with pytest.raises(ValueError) as caught:
            normalize_mobile("9541234210")
        assert "9541234210" not in str(caught.value)

    def test_a_ten_digit_number_starting_977_is_not_stripped(self):
        assert normalize_mobile("9770000000") == "9770000000"

    @pytest.mark.parametrize("table", NON_ASCII_DIGITS)
    def test_digits_of_another_script_are_refused_whole_or_mixed(self, table):
        whole = "9841234210".translate(table)
        mixed = "98" + "41234210".translate(table)
        for raw in (whole, mixed, "+977" + whole):
            with pytest.raises(ValueError):
                normalize_mobile(raw)


class TestNormalizeBank:
    def test_strips_spaces_and_dashes(self):
        assert normalize_bank_number("0012 3456-3921") == "001234563921"

    @pytest.mark.parametrize("raw", ["12345", "1" * 26, "1234a6", ""])
    def test_rejects_wrong_length_or_letters(self, raw):
        with pytest.raises(ValueError):
            normalize_bank_number(raw)

    @pytest.mark.parametrize("table", NON_ASCII_DIGITS)
    def test_digits_of_another_script_are_refused(self, table):
        for raw in ("001234563921".translate(table), "0012" + "34563921".translate(table)):
            with pytest.raises(ValueError):
                normalize_bank_number(raw)

    def test_six_and_twenty_five_digits_are_the_limits(self):
        assert normalize_bank_number("1" * 6) == "1" * 6
        assert normalize_bank_number("1" * 25) == "1" * 25


class TestNormalizeAccount:
    def test_wallets_drop_any_bank_name(self):
        assert normalize_account("ESEWA", "984 123 4210", "Ignored") == ("9841234210", None)
        assert normalize_account("KHALTI", "9861234455", None) == ("9861234455", None)

    def test_bank_needs_a_name_of_two_to_sixty_characters(self):
        assert normalize_account("BANK", "001234563921", "  NIC Asia  ") == ("001234563921", "NIC Asia")
        for name in (None, "", " ", "N", "x" * 61):
            with pytest.raises(ValueError):
                normalize_account("BANK", "001234563921", name)

    def test_unknown_type_is_refused(self):
        with pytest.raises(ValueError):
            normalize_account("PAYPAL", "9841234210", None)

    def test_no_account_is_stored_in_non_ascii_digits(self):
        with pytest.raises(ValueError):
            normalize_account("ESEWA", "9841234210".translate(DEVANAGARI), None)
        with pytest.raises(ValueError):
            normalize_account("BANK", "001234563921".translate(DEVANAGARI), "NIC Asia")


class TestMaskAndLabel:
    def test_wallet_mask_keeps_first_two_and_last_three(self):
        assert mask_number("ESEWA", "9841234210") == "98•••••210"
        assert mask_number("KHALTI", "9861234455") == "98•••••455"

    def test_bank_mask_keeps_the_last_four(self):
        assert mask_number("BANK", "001234563921") == "••••3921"

    def test_labels(self):
        assert account_label("ESEWA", None) == "eSewa"
        assert account_label("KHALTI", None) == "Khalti"
        assert account_label("BANK", "NIC Asia") == "NIC Asia"


class TestListAccounts:
    def test_lists_active_accounts_masked(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = SimpleNamespace(id="therapist-1")
        mock_db.payoutaccount.find_many.return_value = [
            account_row(),
            account_row(id="acc-2", type="BANK", number="001234563921", bankName="NIC Asia"),
        ]

        response = therapist_client.get(PATH)

        assert response.status_code == 200
        assert response.json() == [
            {
                "id": "acc-1",
                "type": "ESEWA",
                "label": "eSewa",
                "maskedNumber": "98•••••210",
                "bankName": None,
                "createdAt": "2026-11-02T08:00:00Z",
            },
            {
                "id": "acc-2",
                "type": "BANK",
                "label": "NIC Asia",
                "maskedNumber": "••••3921",
                "bankName": "NIC Asia",
                "createdAt": "2026-11-02T08:00:00Z",
            },
        ]
        where = mock_db.payoutaccount.find_many.call_args.kwargs["where"]
        assert where == {"therapistId": "therapist-1", "deletedAt": None}

    def test_the_full_number_is_never_in_the_response(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = SimpleNamespace(id="therapist-1")
        mock_db.payoutaccount.find_many.return_value = [account_row()]

        body = therapist_client.get(PATH).text

        assert "9841234210" not in body
        assert "number" not in therapist_client.get(PATH).json()[0]

    def test_a_patient_is_refused(self, patient_client):
        assert patient_client.get(PATH).status_code == 403

    def test_a_therapist_without_a_profile_is_refused(self, therapist_client, mock_db):
        mock_db.therapist.find_unique.return_value = None
        assert therapist_client.get(PATH).status_code == 403


class TestCreateAccount:
    @pytest.fixture(autouse=True)
    def _therapist(self, mock_db):
        mock_db.therapist.find_unique.return_value = SimpleNamespace(id="therapist-1")
        mock_db.payoutaccount.count.return_value = 0
        mock_db.payoutaccount.find_first.return_value = None

    def test_adds_a_wallet(self, therapist_client, mock_db):
        mock_db.payoutaccount.create.return_value = account_row()

        response = therapist_client.post(PATH, json={"type": "ESEWA", "number": "+977 984-123-4210"})

        assert response.status_code == 201
        assert response.json()["maskedNumber"] == "98•••••210"
        assert "9841234210" not in response.text
        data = mock_db.payoutaccount.create.call_args.kwargs["data"]
        assert data == {"therapistId": "therapist-1", "type": "ESEWA", "number": "9841234210", "bankName": None}

    def test_a_number_in_devanagari_digits_is_a_422_and_stores_nothing(self, therapist_client, mock_db):
        number = "98" + "41234210".translate(DEVANAGARI)

        response = therapist_client.post(PATH, json={"type": "ESEWA", "number": number})

        assert response.status_code == 422
        mock_db.payoutaccount.create.assert_not_called()

    def test_adds_a_bank_account(self, therapist_client, mock_db):
        mock_db.payoutaccount.create.return_value = account_row(
            type="BANK", number="001234563921", bankName="NIC Asia"
        )

        response = therapist_client.post(
            PATH, json={"type": "BANK", "number": "0012 3456 3921", "bankName": "NIC Asia"}
        )

        assert response.status_code == 201
        assert response.json()["label"] == "NIC Asia"
        assert response.json()["maskedNumber"] == "••••3921"
        data = mock_db.payoutaccount.create.call_args.kwargs["data"]
        assert data["number"] == "001234563921" and data["bankName"] == "NIC Asia"

    @pytest.mark.parametrize(
        "body",
        [
            {"type": "ESEWA", "number": "12345"},
            {"type": "KHALTI", "number": "9541234210"},
            {"type": "BANK", "number": "001234563921"},
            {"type": "BANK", "number": "123", "bankName": "NIC Asia"},
            {"type": "BANK", "number": "001234563921", "bankName": "N"},
            {"type": "PAYPAL", "number": "9841234210"},
            {"number": "9841234210"},
            {"type": "ESEWA"},
        ],
    )
    def test_invalid_bodies_are_422(self, therapist_client, mock_db, body):
        assert therapist_client.post(PATH, json=body).status_code == 422
        mock_db.payoutaccount.create.assert_not_called()

    def test_the_same_account_twice_is_a_conflict(self, therapist_client, mock_db):
        mock_db.payoutaccount.find_first.return_value = account_row()

        response = therapist_client.post(PATH, json={"type": "ESEWA", "number": "9841234210"})

        assert response.status_code == 409
        mock_db.payoutaccount.create.assert_not_called()
        where = mock_db.payoutaccount.find_first.call_args.kwargs["where"]
        assert where == {
            "therapistId": "therapist-1",
            "type": "ESEWA",
            "number": "9841234210",
            "deletedAt": None,
        }

    def test_a_race_lost_to_the_unique_index_is_a_conflict(self, therapist_client, mock_db):
        mock_db.payoutaccount.create.side_effect = UniqueViolationError(
            {"user_facing_error": {"meta": {"target": ["therapistId", "type", "number"]}}}
        )

        response = therapist_client.post(PATH, json={"type": "ESEWA", "number": "9841234210"})

        assert response.status_code == 409

    def test_a_sixth_account_is_a_conflict(self, therapist_client, mock_db):
        mock_db.payoutaccount.count.return_value = 5

        response = therapist_client.post(PATH, json={"type": "ESEWA", "number": "9841234210"})

        assert response.status_code == 409
        mock_db.payoutaccount.create.assert_not_called()

    def test_the_fifth_account_is_allowed(self, therapist_client, mock_db):
        mock_db.payoutaccount.count.return_value = 4
        mock_db.payoutaccount.create.return_value = account_row()

        assert therapist_client.post(PATH, json={"type": "ESEWA", "number": "9841234210"}).status_code == 201

    def test_the_check_and_insert_run_under_the_therapists_lock(self, therapist_client, mock_db):
        mock_db.payoutaccount.create.return_value = account_row()
        order = []
        mock_db.query_raw = AsyncMock(side_effect=lambda *a, **k: order.append("lock") or [])
        mock_db.payoutaccount.count.side_effect = lambda **k: order.append("count") or 0

        therapist_client.post(PATH, json={"type": "ESEWA", "number": "9841234210"})

        assert order == ["lock", "count"]
        assert "pg_advisory_xact_lock" in mock_db.query_raw.call_args.args[0]
        assert mock_db.query_raw.call_args.args[1] == "therapist-1"

    def test_a_patient_is_refused(self, patient_client):
        assert patient_client.post(PATH, json={"type": "ESEWA", "number": "9841234210"}).status_code == 403


class TestDeleteAccount:
    @pytest.fixture(autouse=True)
    def _therapist(self, mock_db):
        mock_db.therapist.find_unique.return_value = SimpleNamespace(id="therapist-1")
        mock_db.payoutaccount.find_first.return_value = account_row()
        mock_db.payoutrequest.count.return_value = 0

    def test_removes_softly(self, therapist_client, mock_db):
        response = therapist_client.delete(f"{PATH}/acc-1")

        assert response.status_code == 204
        call = mock_db.payoutaccount.update.call_args.kwargs
        assert call["where"] == {"id": "acc-1"}
        assert set(call["data"]) == {"deletedAt"}
        mock_db.payoutaccount.delete.assert_not_called()

    def test_looks_the_account_up_among_the_callers_active_ones(self, therapist_client, mock_db):
        therapist_client.delete(f"{PATH}/acc-1")

        where = mock_db.payoutaccount.find_first.call_args.kwargs["where"]
        assert where == {"id": "acc-1", "therapistId": "therapist-1", "deletedAt": None}

    def test_an_unknown_foreign_or_removed_account_is_404(self, therapist_client, mock_db):
        mock_db.payoutaccount.find_first.return_value = None

        assert therapist_client.delete(f"{PATH}/nope").status_code == 404
        mock_db.payoutaccount.update.assert_not_called()

    def test_refused_while_a_request_in_flight_uses_it(self, therapist_client, mock_db):
        mock_db.payoutrequest.count.return_value = 1

        response = therapist_client.delete(f"{PATH}/acc-1")

        assert response.status_code == 409
        mock_db.payoutaccount.update.assert_not_called()
        where = mock_db.payoutrequest.count.call_args.kwargs["where"]
        assert where == {"accountId": "acc-1", "status": {"in": ["REQUESTED", "APPROVED"]}}

    def test_the_check_and_removal_run_under_the_therapists_lock(self, therapist_client, mock_db):
        order = []
        mock_db.query_raw = AsyncMock(side_effect=lambda *a, **k: order.append("lock") or [])
        mock_db.payoutrequest.count.side_effect = lambda **k: order.append("count") or 0

        therapist_client.delete(f"{PATH}/acc-1")

        assert order == ["lock", "count"]

    def test_a_patient_is_refused(self, patient_client):
        assert patient_client.delete(f"{PATH}/acc-1").status_code == 403
