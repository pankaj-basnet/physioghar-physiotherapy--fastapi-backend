"""Edge-case inputs for the Nepali mobile normaliser (spec FA1 controls from API-R2)."""

from app.services.phone import normalize_nepal_mobile

CASES = {
 "plain": "9841234567",
 "plus977": "+9779841234567",
 "977": "9779841234567",
 "00977": "009779841234567",
 "plus977_0": "+977 0 9841234567",
 "plus977_dash0": "+977-09841234567",
 "0lead": "09841234567",
 "fullwidth": "９８４１２３４５６７",
 "arabicindic": "٩٨٤١٢٣٤٥٦٧",
 "nbsp": "98\u00a041\u00a0234567",
 "trailing_junk": "9841234567abc",
 "leading_junk": "tel:9841234567",
 "ext": "9841234567 ext 1",
 "9digit": "984123456",
 "11digit": "98412345678",
 "plus_mid": "98+41234567",
 "cc977dup": "+977977984123456",
 "lead00_no977": "009841234567",
 "tab": "9841234567\t",
 "india": "+919841234567",
 "long": "9"*500,
 "plus_only": "+",
 "zero_width": "9841\u200b234567",
 "97x_ncell": "9701234567",
 "9779841234": "9779841234",
}


def test_all_valid_forms_collide():
    forms = [CASES[k] for k in ("plain", "plus977", "977", "00977", "plus977_0", "0lead")]
    outs = {normalize_nepal_mobile(f) for f in forms}

    assert len(outs) == 1 and None not in outs


def test_unicode_digits_rejected():
    assert normalize_nepal_mobile(CASES["fullwidth"]) is None
    assert normalize_nepal_mobile(CASES["arabicindic"]) is None


def test_junk_rejected():
    for k in (
        "trailing_junk", "leading_junk", "ext", "plus_mid", "zero_width", "long", "cc977dup", "9digit",
        "11digit", "india",
    ):
        assert normalize_nepal_mobile(CASES[k]) is None, k
