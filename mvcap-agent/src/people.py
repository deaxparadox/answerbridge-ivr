"""Staff directory lookup by spoken name.

Matching is about spelling, not meaning: speech recognition often mangles names, so each
word the caller said is compared to the person's last, legal-first and preferred-first
names with a small tolerance for misspelling. Extensions are never returned to the model.
"""

import difflib
import re
from dataclasses import dataclass

from dataset import Dataset, Target, norm

MATCH_CUTOFF = 0.8
SOUND_ALIKE = 0.82  # a word that only sounds like a name ("Don" for Dawn) scores below any real spelling match
LAST_NAME_ONLY = 0.7  # a last name matched while the first name did not
MIN_SOUND_LENGTH = 3
EXACT = 0.99  # a score at or above this means every word matched a name as spoken
_FILLER = {
    "mr",
    "mrs",
    "ms",
    "miss",
    "dr",
    "doctor",
    "the",
    "please",
    "to",
    "speak",
    "with",
}


@dataclass(frozen=True)
class Person:
    id: int
    display: str
    title: str
    # How the call can reach them: a transfer target, or None with the reason why not.
    target: Target | None
    blocked: str | None
    score: float = 1.0


def _tokens(text: str) -> list[str]:
    return [t for t in re.split(r"[^a-z']+", norm(text)) if t and t not in _FILLER]


def _person(row: dict, index: int, score: float = 1.0) -> Person:
    pid = row.get("id", index)
    preferred = row.get("first_preferred") or row.get("first_legal") or ""
    display = f"{preferred} {row['last_name']}".strip()
    if row.get("internal_only"):
        return Person(
            pid, display, row.get("title") or "", None, "internal_only", score
        )
    if row.get("extension"):
        return Person(
            pid,
            display,
            row.get("title") or "",
            Target("extension", row["extension"]),
            None,
            score,
        )
    if row.get("direct_phone"):
        return Person(
            pid,
            display,
            row.get("title") or "",
            Target("phone", row["direct_phone"]),
            None,
            score,
        )
    return Person(pid, display, row.get("title") or "", None, "no_extension", score)


_SOUNDEX = {
    c: d
    for d, letters in {
        "1": "bfpv",
        "2": "cgjkqsxz",
        "3": "dt",
        "4": "l",
        "5": "mn",
        "6": "r",
    }.items()
    for c in letters
}


def soundex(word: str) -> str:
    """How a word sounds, as a letter and three digits: "Don" and "Dawn" are both D500."""
    letters = [c for c in word.lower() if c.isalpha()]
    if not letters:
        return ""
    code, last = letters[0].upper(), _SOUNDEX.get(letters[0], "")
    for c in letters[1:]:
        digit = _SOUNDEX.get(c, "")
        if digit and digit != last:
            code += digit
        if c not in "hw":  # h and w do not separate two letters with the same sound
            last = digit
    return (code + "000")[:4]


def _word_score(word: str, names: set[str]) -> float:
    """How well one spoken word matches any of a person's names, 0 when it does not."""
    best = max(
        (difflib.SequenceMatcher(None, word, n).ratio() for n in names), default=0.0
    )
    if best >= MATCH_CUTOFF:
        return best
    if len(word) >= MIN_SOUND_LENGTH and any(
        len(n) >= MIN_SOUND_LENGTH and soundex(word) == soundex(n) for n in names
    ):
        return SOUND_ALIKE
    return 0.0


def _names(row: dict) -> set[str]:
    return set(
        _tokens(
            " ".join(
                filter(
                    None,
                    [
                        row["last_name"],
                        row.get("first_legal"),
                        row.get("first_preferred"),
                    ],
                )
            )
        )
    )


def _score(query: list[str], row: dict) -> float:
    names = _names(row)
    total = 0.0
    for word in query:
        best = _word_score(word, names)
        if not best:
            return 0.0  # every word the caller said has to match something
        total += best
    return total / len(query)


def _last_name_score(query: list[str], row: dict) -> float:
    """For a caller whose first name was misheard or is not on file: the last name alone, spelled right."""
    last = _tokens(row["last_name"])
    if not last or last[-1] not in query:
        return 0.0
    return LAST_NAME_ONLY


def search(ds: Dataset, name: str, limit: int = 5) -> list[Person]:
    query = _tokens(name)
    if not query:
        return []
    scored = [(_score(query, row), i, row) for i, row in enumerate(ds.directory)]
    scored = sorted((s for s in scored if s[0] > 0), key=lambda s: -s[0])
    if not scored and len(query) > 1:
        # Only ever a guess: the caller confirms the person by name before any transfer.
        scored = [
            (_last_name_score(query, row), i, row) for i, row in enumerate(ds.directory)
        ]
        scored = [s for s in scored if s[0] > 0]
    if not scored:
        return []
    best = scored[0][0]
    # Keep everyone who matches about as well as the best match: ambiguous names stay ambiguous.
    return [_person(row, i, score) for score, i, row in scored if score >= best - 0.05][
        :limit
    ]


def get(ds: Dataset, person_id: int) -> Person | None:
    for i, row in enumerate(ds.directory):
        if row.get("id", i) == person_id:
            return _person(row, i)
    return None
