"""SCRUM-150: the rules of the bio and portfolio, without a database."""

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.media import (
    first_photo_url,
    is_immutable_photo_file,
    is_public_therapist_file,
    work_photo_token,
    work_thumb_url,
)
from app.services import portfolio_rules as rules
from app.services.therapist_requirements import CERTIFICATION_TYPES


def code_of(exc: HTTPException) -> str:
    return exc.detail["code"]


# --- contact details ------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Call me on 9841234567",
        "Call 984-123-4567 any time",
        "WhatsApp +977 984 123 4567",
        "98 41 23 45 67",
        "01-4412345 evenings",
        "write to anisha@example.com",
        "see https://anisha.example/clinic",
        "visit www.physio-anisha.np",
        "my site anishaphysio.com",
        "wa.me/9779841234567",
    ],
)
def test_contact_details_are_found(text):
    assert rules.has_contact_details(text)


@pytest.mark.parametrize(
    "text",
    [
        "Former national team physio with 11 years of experience.",
        "Worked 2015-2020 at a sports club, then 2021 onwards at home.",
        "Treated 120 patients a year since 2012 2013 2014",
        "MSc in Rehab Science; BPT (2018). 5 days a week.",
        "",
    ],
)
def test_ordinary_bios_are_not_flagged(text):
    assert not rules.has_contact_details(text)


# --- profile content ------------------------------------------------------------


def existing(**over):
    return SimpleNamespace(
        **{"bio": "Old bio", "specialty": "Neuro", "specialties": ["Neuro"], **over}
    )


def check(data, row=None):
    return rules.apply_profile_content_rules(data, row if row is not None else existing())


class TestBio:
    def test_500_characters_are_fine(self):
        assert check({"bio": "a" * 500})["bio"] == "a" * 500

    def test_501_is_refused_with_a_code(self):
        with pytest.raises(HTTPException) as err:
            check({"bio": "a" * 501})

        assert err.value.status_code == 422
        assert err.value.detail["field"] == "bio"
        assert code_of(err.value) == "BIO_TOO_LONG"

    def test_the_bio_is_trimmed_before_it_is_counted(self):
        assert check({"bio": "  " + "a" * 500 + "  "})["bio"] == "a" * 500

    def test_a_longer_old_bio_that_is_not_changed_does_not_block_the_save(self):
        old = "a" * 700
        assert check({"bio": old, "experience": 3}, existing(bio=old))["bio"] == old

    def test_a_phone_number_in_the_bio_is_refused(self):
        with pytest.raises(HTTPException) as err:
            check({"bio": "Book me directly on 9841234567"})

        assert code_of(err.value) == "CONTACT_DETAILS"

    def test_an_old_bio_with_a_number_can_stay_while_it_is_unchanged(self):
        old = "Reach me on 9841234567"
        assert check({"bio": old}, existing(bio=old))["bio"] == old


class TestHeadline:
    def test_80_characters_fit(self):
        assert check({"headline": "h" * 80})["headline"] == "h" * 80

    def test_81_do_not(self):
        with pytest.raises(HTTPException) as err:
            check({"headline": "h" * 81})

        assert code_of(err.value) == "HEADLINE_TOO_LONG"

    def test_contact_details_are_refused(self):
        with pytest.raises(HTTPException) as err:
            check({"headline": "Physio, mail me: a@b.com"})

        assert err.value.detail["field"] == "headline"

    def test_an_empty_headline_is_kept_so_the_service_can_clear_it(self):
        assert check({"headline": "   "})["headline"] == ""


class TestSpecialties:
    def test_the_first_one_becomes_the_specialty(self):
        data = check({"specialties": ["Pediatric", "Neuro"]})

        assert data["specialties"] == ["Pediatric", "Neuro"]
        assert data["specialty"] == "Pediatric"

    def test_a_legacy_client_sending_only_specialty_gets_a_list_to_match(self):
        data = check({"specialty": " Geriatric & neuro "})

        assert data["specialty"] == "Geriatric & neuro"
        assert data["specialties"] == ["Geriatric & neuro"]

    def test_sending_back_the_unchanged_specialty_leaves_the_list_alone(self):
        row = existing(specialty="Neuro", specialties=["Neuro", "Pediatric"])

        data = check({"specialty": "Neuro", "bio": "New"}, row)

        assert "specialty" not in data and "specialties" not in data

    def test_none_is_refused(self):
        with pytest.raises(HTTPException) as err:
            check({"specialties": []})

        assert err.value.detail["message"] == "Add at least one specialization."
        assert code_of(err.value) == "SPECIALTY_REQUIRED"

    def test_only_the_five_are_offered(self):
        with pytest.raises(HTTPException) as err:
            check({"specialties": ["Astrology"]})

        assert code_of(err.value) == "SPECIALTY_UNKNOWN"

    def test_a_specialty_the_therapist_already_has_may_stay(self):
        row = existing(specialty="Geriatric", specialties=["Geriatric"])

        assert check({"specialties": ["Geriatric", "Neuro"]}, row)["specialty"] == "Geriatric"

    def test_a_stale_list_does_not_unlock_values(self):
        # specialty was changed by an admin; the list still has the old one.
        row = existing(specialty="Neuro", specialties=["Geriatric", "Musculoskeletal"])

        with pytest.raises(HTTPException):
            check({"specialties": ["Geriatric"]}, row)

    def test_duplicates_collapse_and_six_are_too_many(self):
        assert check({"specialties": ["Neuro", "Neuro"]})["specialties"] == ["Neuro"]
        row = existing(specialty="A", specialties=["A", "B", "C", "D", "E", "F"])
        with pytest.raises(HTTPException) as err:
            check({"specialties": ["A", "B", "C", "D", "E", "F"]}, row)
        assert code_of(err.value) == "TOO_MANY_SPECIALTIES"

    def test_a_write_without_specialties_does_not_invent_them(self):
        data = check({"bio": "New"})

        assert "specialties" not in data and "specialty" not in data


class TestLanguages:
    def test_codes_are_lowercased(self):
        assert check({"languages": ["NE", "en"]})["languages"] == ["ne", "en"]

    def test_at_least_one(self):
        with pytest.raises(HTTPException) as err:
            check({"languages": []})

        assert code_of(err.value) == "LANGUAGE_REQUIRED"

    def test_only_listed_codes(self):
        with pytest.raises(HTTPException) as err:
            check({"languages": ["ne", "fr"]})

        assert code_of(err.value) == "LANGUAGE_UNKNOWN"


class TestEffectiveSpecialties:
    def test_the_list_is_used_while_its_first_entry_is_the_specialty(self):
        assert rules.effective_specialties(["Neuro", "Pediatric"], "Neuro") == ["Neuro", "Pediatric"]

    def test_a_lagging_list_gives_way_to_the_specialty(self):
        assert rules.effective_specialties(["Neuro", "Pediatric"], "Geriatric") == ["Geriatric"]

    def test_an_empty_list_falls_back_to_the_specialty(self):
        assert rules.effective_specialties([], "Neuro") == ["Neuro"]
        assert rules.effective_specialties(None, "Neuro") == ["Neuro"]


# --- files ----------------------------------------------------------------------


class TestFiles:
    def test_jpg_png_pdf_pass(self):
        for name in ("a.jpg", "A.JPEG", "b.png", "c.PDF"):
            assert rules.check_file_name_and_size(name, 10)

    @pytest.mark.parametrize("name", ["a.gif", "b.webp", "c.docx", "d", "e.exe"])
    def test_other_types_are_400(self, name):
        with pytest.raises(HTTPException) as err:
            rules.check_file_name_and_size(name, 10)

        assert err.value.status_code == 400 and code_of(err.value) == "FILE_TYPE"

    def test_five_megabytes_is_the_limit(self):
        assert rules.check_file_name_and_size("a.pdf", 5 * 1024 * 1024) == ".pdf"
        with pytest.raises(HTTPException) as err:
            rules.check_file_name_and_size("a.pdf", 5 * 1024 * 1024 + 1)

        assert err.value.status_code == 413
        assert err.value.detail["message"] == "The file must be 5 MB or smaller"

    def test_images_only_for_work_photos(self):
        with pytest.raises(HTTPException) as err:
            rules.check_file_name_and_size("a.pdf", 10, rules.IMAGE_EXTENSIONS)

        assert "JPG or PNG" in err.value.detail["message"]


# --- document slots --------------------------------------------------------------


@pytest.mark.parametrize(
    "document_type,slot",
    [
        ("NMC license", rules.NMC_LICENSE),
        ("Practice license", rules.NMC_LICENSE),
        ("Professional License", rules.NMC_LICENSE),
        ("Certification", rules.EDUCATION_CERT),
        ("Degree Certificate", rules.EDUCATION_CERT),
        ("Educational Certificate", rules.EDUCATION_CERT),
        ("Experience Certificate", rules.EXPERIENCE_CERT),
        ("Citizenship / ID", rules.CITIZENSHIP_ID),
        ("ID Proof", rules.CITIZENSHIP_ID),
        ("Government ID", rules.CITIZENSHIP_ID),
        ("PAN Card", None),
        ("Additional document", None),
        (None, None),
    ],
)
def test_slot_for_type(document_type, slot):
    assert rules.slot_for_type(document_type) == slot


def test_each_slot_writes_a_type_that_reads_back_as_the_same_slot():
    for slot, (document_type, _) in rules.DOCUMENT_SLOTS.items():
        assert rules.slot_for_type(document_type) == slot


def test_three_slots_are_required_and_experience_is_not():
    assert {s for s, (_, required) in rules.DOCUMENT_SLOTS.items() if required} == {
        rules.NMC_LICENSE,
        rules.CITIZENSHIP_ID,
        rules.EDUCATION_CERT,
    }


def test_a_stored_slot_wins_over_the_type():
    row = SimpleNamespace(slot=rules.CITIZENSHIP_ID, documentType="NMC license")

    assert rules.document_slot(row) == rules.CITIZENSHIP_ID


# --- the migration reads documents the way the code does -------------------------

SQL = (
    Path(__file__).resolve().parent.parent
    / "prisma"
    / "migrations"
    / "20261123130000_therapist_portfolio"
    / "migration.sql"
).read_text(encoding="utf-8")


def test_the_backfill_lists_the_same_certification_types():
    listed = re.search(r"IN \(([^)]*)\)\s+THEN 'EDUCATION_CERT'", SQL).group(1)

    assert set(re.findall(r"'([^']+)'", listed)) == set(CERTIFICATION_TYPES)


def test_the_backfill_names_the_same_citizenship_and_licence_words():
    for word in ("citizen", "id proof", "government id", "national id", "nmc", "licen", "experience"):
        assert f"%{word}%" in SQL


def test_the_migration_keeps_specialty_text_as_it_is():
    assert 'SET "specialties" = ARRAY["specialty"]' in SQL
    assert 'SET "specialty"' not in SQL


# --- work photo file names --------------------------------------------------------


class TestWorkPhotoNames:
    URL = "/api/v1/uploads/therapists/t-1/work-ab12cd.jpg"

    def test_the_thumbnail_follows_the_photo(self):
        assert work_thumb_url(self.URL) == "/api/v1/uploads/therapists/t-1/work-thumb-ab12cd.jpg"
        assert work_photo_token(self.URL) == "ab12cd"

    def test_a_work_photo_is_never_the_avatar(self):
        assert first_photo_url(self.URL) is None

    def test_profile_photo_urls_are_not_work_photos(self):
        assert work_photo_token("/x/photo-ab12.jpg") is None
        assert work_thumb_url("/x/photo-ab12.jpg") is None

    def test_work_files_are_public_and_cacheable_like_photos(self):
        for name in ("work-ab12.jpg", "work-thumb-ab12.jpg", "photo-ab12.jpg", "thumb-ab12.jpg"):
            assert is_public_therapist_file(name) and is_immutable_photo_file(name)

    @pytest.mark.parametrize("name", ["0123abcd.pdf", "work-ab12.pdf", "work-.jpg", "cert-ab12.jpg", "work-Z.jpg"])
    def test_anything_else_is_a_document(self, name):
        assert not is_public_therapist_file(name)
