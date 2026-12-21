"""Name-search ranking and a small set of bounded catalog spelling alternatives."""

from __future__ import annotations

import re
from functools import lru_cache

from rapidfuzz.fuzz import ratio

from app.matching.normalize import to_latin

_NOIZE = re.compile(r"(?<!\w)(?:ной[зс](?:е|э)?|noyz|noiz)\s*[-. ]?\s*(?:м[сc]|m[cсs])(?!\w)", re.I)


def catalog_query(query: str) -> str:
    # The English spelling is not produced by letter-by-letter transliteration.
    return _NOIZE.sub("Noize MC", query.strip())


def primary_query(query: str) -> str:
    canonical = catalog_query(query)
    return to_latin(canonical) if canonical != query.strip() else canonical


@lru_cache(maxsize=16384)
def words(text: str) -> tuple[str, ...]:
    return tuple(to_latin(catalog_query(text)).split())


@lru_cache(maxsize=32768)
def _name_parts(fields: tuple[str, ...]) -> tuple[tuple[tuple[str, ...], ...], frozenset[str]]:
    # Fuzzy searches revisit the same library for each spelling. A metadata edit changes the key.
    parts = tuple(words(field) for field in fields if field)
    return parts, frozenset(word for part in parts for word in part)


def name_score(query: tuple[str, ...], *fields: str) -> float:
    if not query:
        return 0
    parts, candidates = _name_parts(fields)
    if not candidates:
        return 0
    scores = []
    for word in query:
        if word in candidates:
            scores.append(1.0)
        elif len(word) >= 3 and any(other.startswith(word) for other in candidates):
            scores.append(0.9)
        elif len(word) >= 4:
            best = max((ratio(word, other) for other in candidates if abs(len(word) - len(other)) <= 2), default=0)
            if best < 72:
                return 0
            scores.append(best / 100)
        else:
            return 0
    exact_field = query in parts
    return sum(scores) / len(scores) + (0.12 if exact_field else 0)


def exact_name(query: tuple[str, ...], title: str, *artists: str) -> bool:
    """A complete title, optionally combined with the artist in either order."""
    name = words(title)
    if query == name:
        return True
    return any(query in (name + artist, artist + name) for value in artists if (artist := words(value)))


def alternatives(query: str) -> list[str]:
    romanized = " ".join(words(query))
    raw_words = re.findall(r"[^\W_]+", query)
    long_words = sorted(dict.fromkeys(raw_words), key=len, reverse=True)
    variants = [romanized]
    if _NOIZE.search(query) and romanized != "noize mc":
        variants.append("Noize MC")
    for word in long_words[:2]:
        if len(word) >= 5:
            variants.append(word[:max(3, len(word) - 3)])
    return list(dict.fromkeys(v for v in variants if v and v.casefold() != query.casefold()))[:3]
