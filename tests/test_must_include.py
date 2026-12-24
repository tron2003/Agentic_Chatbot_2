from agentic_chatbot.evals.metrics import includes_all


def test_a_bare_number_must_stand_on_its_own():
    assert includes_all("There are 4 failed rows.", ["4"]) == 1.0
    assert includes_all("It is **11.6**, rounded.", ["11.6"]) == 1.0
    assert includes_all("The total is 4.", ["4"]) == 1.0
    for wrong in ("In 2026 it rose.", "About 3.4 parcels.", "See the source [4].", "Row DL-004.", "14 rows"):
        assert includes_all(wrong, ["4"]) == 0.0, wrong


def test_a_typographic_hyphen_is_a_hyphen():
    assert includes_all("Producers get KQ\u2011507 errors.", ["KQ-507"]) == 1.0


def test_text_is_still_found_anywhere():
    assert includes_all("Kept for 400 days.", ["400 days"]) == 1.0
