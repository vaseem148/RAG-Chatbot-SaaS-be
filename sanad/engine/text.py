"""Words, sentences and numbers, in every script that visitors write.

Search needs the same word form on both sides ("cancelling", "cancelled" -> "cancel"), highlights need
the exact place of a sentence, and the check of an answer needs its numbers. All three live here.
"""

import re
import unicodedata
from collections.abc import Iterable
from functools import lru_cache

import snowballstemmer


def _mark_ranges() -> str:
    """Vowel signs and accents. Python's \\w leaves them out, which would cut Tamil words to pieces."""
    marks = [c for c in range(0x300, 0x10000) if unicodedata.category(chr(c)) in ("Mn", "Mc")]
    out, start, last = [], marks[0], marks[0]
    for c in [*marks[1:], 0x110000]:
        if c != last + 1:
            out.append(f"\\u{start:04x}-\\u{last:04x}" if last > start else f"\\u{start:04x}")
            start = c
        last = c
    return "".join(out) + "\\u200c\\u200d"


_LETTER = rf"(?:[^\W\d_]|[{_mark_ranges()}])"
_WORD = re.compile(rf"\d+(?:\.\d+)?|{_LETTER}+(?:['’]{_LETTER}+)?")
_COMPOUND = re.compile(rf"{_LETTER}+(?:-{_LETTER}+)+")
_THOUSANDS = re.compile(r"(?<=\d)[,\u066c](?=\d{2,3}(?!\d))")

STOP_WORDS = frozenset(
    """a an the is are was were be been being am do does did doing have has had having i you he she it we they me my
    mine your yours his her hers its our ours their them us this that these those of in on at to for from by with
    about as into and or but if then than so what which who whom whose when where why how can could should would may
    might will shall must not no there here any some all please tell give want need get got it's i'm don't doesn't
    can't""".split()  # noqa: SIM905 - easier to read and to change than a list
)

_STEMMERS = {
    "latin": snowballstemmer.stemmer("english"),
    "tamil": snowballstemmer.stemmer("tamil"),
    "arabic": snowballstemmer.stemmer("arabic"),
    "devanagari": snowballstemmer.stemmer("hindi"),
}


def script_of(char: str) -> str:
    code = ord(char)
    if code < 0x250:
        return "latin"
    for name, low, high in (
        ("tamil", 0x0B80, 0x0BFF), ("devanagari", 0x0900, 0x097F), ("arabic", 0x0600, 0x06FF),
        ("telugu", 0x0C00, 0x0C7F), ("kannada", 0x0C80, 0x0CFF), ("malayalam", 0x0D00, 0x0D7F),
        ("bengali", 0x0980, 0x09FF), ("gujarati", 0x0A80, 0x0AFF),
    ):  # fmt: skip
        if low <= code <= high:
            return name
    return "other"


@lru_cache(maxsize=20_000)
def stem(word: str) -> str:
    stemmer = _STEMMERS.get(script_of(word[0]))
    # The Tamil stemmer reduces a few short words to nothing.
    return str(stemmer.stemWord(word)) or word if stemmer is not None else word


def plain_digits(text: str) -> str:
    """௧௦௦, १०० and ١٠٠ become 100."""
    if text.isascii():
        return text
    return "".join(str(unicodedata.digit(c)) if c.isdigit() and not c.isascii() else c for c in text)


def words(text: str) -> list[str]:
    """Lower-case words and numbers. 1,500 is one number, 100Mbps are two words, Wi-Fi is also wifi."""
    text = _THOUSANDS.sub("", plain_digits(text.lower()))
    found = _WORD.findall(text)
    found += [m.replace("-", "") for m in _COMPOUND.findall(text)]
    return [w.replace("’", "'") for w in found]


def lexemes(text: str) -> list[str]:
    """The search form of a text: word stems without the words that every sentence has."""
    out = []
    for word in words(text):
        if word in STOP_WORDS or word == "s":
            continue
        base = word.removesuffix("'s")
        out.append(stem(base) if base else word)
    return out


def tsvector(items: Iterable[str]) -> str:
    """The text form of a PostgreSQL tsvector with positions, from words we have stemmed ourselves."""
    places: dict[str, list[int]] = {}
    for position, item in enumerate(items, start=1):
        places.setdefault(item[:200], []).append(min(position, 16_383))
    quoted = (
        "'" + word.replace("\\", "\\\\").replace("'", "''") + "':" + ",".join(map(str, found[:255]))
        for word, found in sorted(places.items())
    )
    return " ".join(quoted)


# --- Sentences -----------------------------------------------------------------------------------

_ABBREVIATIONS = frozenset(
    """mr mrs ms dr prof sr jr st no nos nr vs etc eg e.g i.e ie approx fig inc ltd co corp dept est min max tel ext
    jan feb mar apr jun jul aug sep sept oct nov dec mon tue wed thu fri sat sun rs a.m p.m art sec vol pp ed""".split()  # noqa: SIM905
)
_END = re.compile(r"[.!?…؟।॥]+[\"'”’)\]]*(?=\s)|\n+")
_LONG_SENTENCE = 110  # words


def sentences(text: str) -> list[tuple[int, int]]:
    """Start and end of every sentence. Line breaks always end one."""
    out: list[tuple[int, int]] = []
    start = 0
    for match in _END.finditer(text + "\n"):
        end = min(match.end(), len(text))
        if match.group()[0] == "." and not _is_end(text, match.start(), end):
            continue
        _add(text, start, end, out)
        start = end
    _add(text, start, len(text), out)
    return out


def _is_end(text: str, dot: int, end: int) -> bool:
    before = re.search(r"[^\s(\[\"“]+$", text[:dot])
    word = before.group() if before else ""
    following = text[end:].lstrip()
    if following and following[0].islower():
        return False
    if word.lower() in _ABBREVIATIONS:
        # "No. 12" goes on, "at 5 p.m. The shop" does not.
        return word.lower() in ("a.m", "p.m", "etc") and bool(following) and following[0].isupper()
    # Initials: "T. Nagar", "K.K. Nagar", and the numbers of a list: "1. Push the cable. 2. Wait."
    if re.fullmatch(r"(?:[A-Z]\.)*[A-Z]", word):
        return False
    before_word = text[: dot - len(word)].rstrip()
    return not (re.fullmatch(r"\d{1,2}", word) and (not before_word or before_word[-1] in ".!?:;"))


def _add(text: str, start: int, end: int, out: list[tuple[int, int]]) -> None:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    if start >= end:
        return
    # A text without full stops (a scanned form, a list in one line) is cut at commas or spaces.
    while text.count(" ", start, end) > _LONG_SENTENCE:
        cut, spaces, comma = start, 0, 0
        for i in range(start, end):
            if text[i] == " ":
                spaces += 1
                if spaces >= _LONG_SENTENCE // 2 and text[i - 1] in ",;:":
                    comma = i
                if spaces == _LONG_SENTENCE:
                    cut = comma or i
                    break
        out.append((start, cut))
        start = cut + 1
    out.append((start, end))


# --- Numbers -------------------------------------------------------------------------------------

_NUMBER = re.compile(r"\d+(?:\.\d+)*")
_CLOCK = re.compile(r"(?<!\d)(\d{1,2}):(\d{2})(?!\d)")
_NUMBER_WORDS = {
    w: str(n)
    for n, w in enumerate(
        [
            "zero",
            "one",
            "two",
            "three",
            "four",
            "five",
            "six",
            "seven",
            "eight",
            "nine",
            "ten",
            "eleven",
            "twelve",
            "thirteen",
            "fourteen",
            "fifteen",
            "sixteen",
            "seventeen",
            "eighteen",
            "nineteen",
            "twenty",
        ]
    )
} | {"thirty": "30", "forty": "40", "fifty": "50", "sixty": "60", "ninety": "90", "hundred": "100", "half": "0.5"}


def numbers(text: str) -> set[str]:
    """The numbers of a text in one spelling: ₹1,500.00 -> 1500, 18:00 -> 18, 6:30 -> 6.30."""
    found = set()
    text = _CLOCK.sub(lambda m: m[1] if m[2] == "00" else f"{m[1]}.{m[2]}", plain_digits(text))
    for number in _NUMBER.findall(_THOUSANDS.sub("", text)):
        whole, _, rest = number.partition(".")
        value = whole.lstrip("0") or "0"
        found.add(value if not rest.strip("0") else f"{value}.{rest}")
    return found


def number_words(text: str) -> set[str]:
    """Numbers that a text spells out: "two years" also backs "2 years"."""
    return {_NUMBER_WORDS[w] for w in words(text) if w in _NUMBER_WORDS}


def clean(text: str) -> str:
    """One space between words, no control characters, composed accents."""
    text = unicodedata.normalize("NFC", text.replace("\u00ad", "").replace("\ufeff", ""))
    text = "".join(c if c.isprintable() or c in "\n\t\u200c\u200d" else " " for c in text)
    return re.sub(r"[ \t\u00a0\u2000-\u200a\u202f\u3000]+", " ", re.sub(r" *\n+ *", "\n", text)).strip()


def shorten(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit * 0.6 else cut).rstrip(" ,;:.") + "…"
