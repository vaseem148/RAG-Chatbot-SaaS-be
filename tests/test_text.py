"""Words, sentences and numbers in five scripts."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from sanad.engine import lang
from sanad.engine.gate import stranger
from sanad.engine.text import lexemes, number_words, numbers, sentences, shorten, stem, tsvector, words


def cut(text: str) -> list[str]:
    return [text[a:b] for a, b in sentences(text)]


def test_sentences_end_where_they_end() -> None:
    assert cut("We open at 9 a.m. The shop closes at 8 p.m. every day.") == [
        "We open at 9 a.m.",
        "The shop closes at 8 p.m. every day.",
    ]
    assert cut("Our shop is in T. Nagar. It costs Rs. 500, e.g. for a flat.") == [
        "Our shop is in T. Nagar.",
        "It costs Rs. 500, e.g. for a flat.",
    ]
    assert cut("1. Push the cable. 2. Wait.") == ["1. Push the cable.", "2. Wait."]
    assert cut("நன்றி. மீண்டும் வருக! कैसे हैं? मैं ठीक हूँ। كيف حالك؟ بخير.") == [
        "நன்றி.", "மீண்டும் வருக!", "कैसे हैं?", "मैं ठीक हूँ।", "كيف حالك؟", "بخير.",
    ]  # fmt: skip


@given(st.text(max_size=400))
def test_sentences_never_lose_a_letter(text: str) -> None:
    places = sentences(text)
    assert all(a < b for a, b in places)
    assert all(x[1] <= y[0] for x, y in zip(places, places[1:], strict=False))
    covered = {i for a, b in places for i in range(a, b)}
    assert all(c.isspace() for i, c in enumerate(text) if i not in covered)


def test_words_keep_tamil_letters_together() -> None:
    assert words("ரவுட்டருக்கான முன்பணம் ₹1,500") == ["ரவுட்டருக்கான", "முன்பணம்", "1500"]
    assert "wifi" in words("Wi-Fi")
    assert words("100Mbps") == ["100", "mbps"]


def test_forms_of_a_word_meet() -> None:
    assert stem("cancelling") == stem("cancelled") == stem("cancel")
    assert lexemes("Is the refund on its way?") == ["refund", "way"]


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("₹1,500.00 and 1,00,000", {"1500", "100000"}),
        ("open 09:00 to 18:30", {"9", "18.30"}),
        ("௧௦௦ ரூபாய், १०० रुपये, ١٠٠", {"100"}),
        ("version 2.10", {"2.10"}),
    ],
)
def test_numbers(text: str, found: set[str]) -> None:
    assert numbers(text) == found


def test_number_words() -> None:
    assert number_words("two years and fifteen days") == {"2", "15"}


@given(st.lists(st.text(min_size=1, max_size=12), min_size=1, max_size=20))
def test_tsvector_escapes_quotes(items: list[str]) -> None:
    made = tsvector([*items, "it's", "back\\slash"])
    assert "'it''s':" in made
    assert "'back\\\\slash':" in made


def test_shorten() -> None:
    assert shorten("a short text", 40) == "a short text"
    assert shorten("this is a rather long sentence about nothing", 20) == "this is a rather…"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("How long does a refund take?", "en"),
        ("பணம் எப்போது வரும்?", "ta"),
        ("panam eppo varum?", "tl"),
        ("refund epdi vaangradhu", "tl"),
        ("पैसा कब आएगा?", "hi"),
        ("متى يصل المبلغ؟", "ar"),
        ("Do you serve Velachery?", "en"),
        ("What does TV Full cost?", "en"),
    ],
)
def test_language(text: str, code: str) -> None:
    assert lang.detect(text) == code


def test_every_language_can_say_everything() -> None:
    keys = {code: set(phrases) for code, phrases in lang.PHRASES.items()}
    assert all(found == keys["en"] for found in keys.values())


@pytest.mark.parametrize(
    "text", ["Can I talk to a person?", "aal kitta pesanum", "ஒருவரிடம் பேச வேண்டும்", "أريد التحدث مع موظف"]
)
def test_wants_a_person(text: str) -> None:
    assert lang.wants_person(text)


@pytest.mark.parametrize(
    "text", ["How many people can use the guest network?", "Is there a contact person for offices"]
)
def test_does_not_want_a_person(text: str) -> None:
    assert not lang.wants_person(text)


def test_small_talk() -> None:
    assert lang.small_talk("Hi there!") == "hello"
    assert lang.small_talk("நன்றி") == "thanks"
    assert lang.small_talk("hi, how long does a refund take?") is None


def test_a_name_with_another_number_is_a_stranger() -> None:
    plans = "Plan: Nest 100; Price: ₹699\nPlan: Nest 200; Price: ₹999"
    assert stranger("What does Nest 300 cost?", plans) == "Nest 300"
    assert stranger("What does Nest 200 cost?", plans) == ""
    assert stranger("Do you serve PIN code 605001?", "PIN code: 600042; Area: Velachery") == "605001"
    assert stranger("Is there a plan with 2 Gbps?", "1 Gbps for ₹2,999") == "2 Gbps"
    assert stranger("Can I pay after 10 days?", "Pay within 15 days.") == ""
