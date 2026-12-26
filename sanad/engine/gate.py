"""Does Sanad know the answer?

Three signals decide:

* The judge says how well the best passage fits the question. It is the strongest signal, but it likes
  passages on the same subject, also when they do not hold the answer.
* The reader, trained on questions without an answer, says whether the answer is really in the text. It
  knows only English and is lost in tables, so it has a small say.
* A name with a number that the passage does not contain (Nest 300, PIN code 605001) rules it out.

A small formula turns the first two into the chance that the answer is there. `scripts/calibrate.py` finds
its weights and prints how often it is right.
"""

import math
import re
from dataclasses import asdict, dataclass
from typing import Any, Literal

from sanad.engine.text import numbers, plain_digits

Strictness = Literal["careful", "balanced", "helpful"]

# How sure Sanad has to be. Careful bots say "I don't know" more often.
NEEDED: dict[str, float] = {"careful": 0.7, "balanced": 0.55, "helpful": 0.3}

# Found by scripts/calibrate.py: judge, reader, constant.
ENGLISH = (0.73, 0.53, -0.04)
OTHERS = (1.12, 0.0, 2.63)

HOPELESS = 0.04  # below this chance Claude is not even asked
JUDGE_CAP = 4.0


@dataclass(frozen=True)
class Signals:
    judge: float
    reader: float | None  # None: a table, or not an English question
    stranger: str = ""  # a name with a number that the passage does not have
    english: bool = True


@dataclass(frozen=True)
class Verdict:
    known: bool
    chance: float
    needed: float
    signals: Signals

    def as_json(self) -> dict[str, Any]:
        s = asdict(self.signals)
        s["judge"] = round(self.signals.judge, 2)
        s["reader"] = None if self.signals.reader is None else round(self.signals.reader, 1)
        return {"known": self.known, "chance": round(self.chance, 3), "needed": self.needed, **s}


def features(s: Signals) -> tuple[float, float, float]:
    reader = 0.0 if s.reader is None else math.tanh(s.reader / 12)
    return (min(s.judge, JUDGE_CAP), reader, 1.0)


def chance(s: Signals) -> float:
    if s.stranger:
        return 0.02
    weights = ENGLISH if s.english else OTHERS
    z = sum(w * x for w, x in zip(weights, features(s), strict=True))
    return 1 / (1 + math.exp(-max(-30.0, min(30.0, z))))


def decide(signals: Signals, strictness: str) -> Verdict:
    needed = NEEDED[strictness]
    sure = chance(signals)
    return Verdict(sure >= needed, sure, needed, signals)


_NAMED = re.compile(
    r"\b(?!(?:in|on|at|for|after|before|within|than|about|over|under|only|and|or|the|is|to|of|with|my|by|are|have|has|had|paid|"
    r"used|than|every|all|next|last|these|those|first|from|need|get|got|want|when|how|can)\b)([a-z]{3,}) (\d{2,})\b(?! ?(?:%|₹|rs|days?|"
    r"months?|years?|hours?|minutes?|weeks?|people|persons|percent|rupees|times?))",
    re.I,
)
_SPEED = re.compile(r"\b(\d+(?:\.\d+)?) ?([gm])bps\b", re.I)


def stranger(question: str, passage: str) -> str:
    """`Nest 300`, `PIN code 605001` or `2 Gbps` in the question, and not in the passage."""
    question = plain_digits(question)
    known = numbers(passage)
    for number in re.finditer(r"(?<![\d,.])\d{4,}(?![\d,.]*\d)", question):
        if number.group().lstrip("0") not in known:
            return number.group()
    for match in _SPEED.finditer(question):
        speeds = {(m[1], m[2].lower()) for m in _SPEED.finditer(passage)}
        if speeds and (match[1], match[2].lower()) not in speeds:
            return match.group()
    for match in _NAMED.finditer(question):
        # The passage speaks of the same family of names (Nest 100, Nest 200), but not of this one.
        if match[2] not in known and re.search(rf"\b{re.escape(match[1])} \d", passage, re.I):
            return match.group()
    return ""
