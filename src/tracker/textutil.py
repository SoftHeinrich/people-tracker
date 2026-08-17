"""Text normalization helpers shared by the models, the dedupe stage and the adapters.

Everything here must be deterministic and dependency-free: normalized titles are used
as dedupe keys and as inputs to `paper_id`, so a change in behaviour here silently
re-keys the whole store.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata

# LaTeX-ish leftovers that routinely survive into bibliographic titles.
_LATEX_COMMAND = re.compile(r"\\[a-zA-Z]+\s*")
_MATH_DELIM = re.compile(r"\$+")
_HTML_TAG = re.compile(r"<[^>]{1,40}>")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_WHITESPACE = re.compile(r"\s+")

_DOI_PREFIXES = (
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "doi:",
)

_ARXIV_ID = re.compile(r"(\d{4}\.\d{4,5})(v\d+)?|([a-z\-]+(\.[A-Z]{2})?/\d{7})(v\d+)?")


# Characters NFKD leaves alone because they are letters in their own right.
_LIGATURES = str.maketrans({"ß": "ss", "ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "đ": "d", "Đ": "D", "ł": "l", "Ł": "L", "ð": "d", "þ": "th"})


def fold_diacritics(text: str) -> str:
    """Strip accents: 'Müller' -> 'Muller', 'Poincaré' -> 'Poincare', 'Reiß' -> 'Reiss'."""
    decomposed = unicodedata.normalize("NFKD", text.translate(_LIGATURES))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_title(title: str) -> str:
    """Collapse a title to a comparison key.

    Lowercases, drops LaTeX commands and math delimiters, folds diacritics, and
    removes everything that is not alphanumeric. Whitespace becomes a single space
    so that word boundaries survive for fuzzy matching.
    """
    text = _HTML_TAG.sub(" ", title)
    text = _LATEX_COMMAND.sub(" ", text)
    text = _MATH_DELIM.sub(" ", text)
    text = fold_diacritics(text).lower()
    text = _NON_ALNUM.sub(" ", text)
    return _WHITESPACE.sub(" ", text).strip()


def normalize_doi(doi: str | None) -> str | None:
    """Return a bare lowercase DOI ('10.1145/1234.5678') or None."""
    if not doi:
        return None
    value = doi.strip()
    lowered = value.lower()
    for prefix in _DOI_PREFIXES:
        if lowered.startswith(prefix):
            value = value[len(prefix) :]
            break
    value = value.strip().lower().rstrip(".")
    return value or None


def normalize_arxiv_id(raw: str | None) -> str | None:
    """Extract a bare arXiv id, dropping any URL wrapper and version suffix."""
    if not raw:
        return None
    match = _ARXIV_ID.search(raw.strip())
    if not match:
        return None
    return (match.group(1) or match.group(3) or "").lower() or None


def normalize_orcid(raw: str | None) -> str | None:
    """Return a bare ORCID ('0000-0002-1825-0097') or None."""
    if not raw:
        return None
    digits = re.sub(r"[^0-9xX]", "", raw).upper()
    if len(digits) != 16:
        return None
    return "-".join(digits[i : i + 4] for i in range(0, 16, 4))


_DBLP_HOMONYM = re.compile(r"\s+\d{4}$")


def strip_homonym_marker(name: str) -> str:
    """'Peter Sanders 0001' -> 'Peter Sanders'.

    DBLP appends a four-digit marker to tell same-named people apart. It belongs to DBLP's
    namespace and nowhere else: carried into an ORCID, Semantic Scholar or arXiv query it
    matches nothing at all, which is exactly what it did before this existed.
    """
    return _DBLP_HOMONYM.sub("", name.strip())


def surname(name: str) -> str:
    """Best-effort last name from a display name, normalized for comparison.

    Handles 'Jane Zhang', 'Zhang, Jane' and 'Jane van der Berg'.
    """
    cleaned = fold_diacritics(name).strip()
    if not cleaned:
        return ""
    if "," in cleaned:
        cleaned = cleaned.split(",", 1)[0]
        parts = cleaned.split()
    else:
        parts = cleaned.split()
        # Keep lowercase nobiliary particles attached: 'van der Berg'.
        for index, part in enumerate(parts[:-1]):
            if part.islower() and index > 0:
                parts = parts[index:]
                break
        else:
            parts = parts[-1:]
    return _NON_ALNUM.sub(" ", " ".join(parts).lower()).strip()


def initial(name: str) -> str:
    """First letter of the given name: 'Zhang, Wei' and 'Wei Zhang' both give 'w'."""
    cleaned = fold_diacritics(name).strip()
    if not cleaned:
        return ""
    given = cleaned.split(",", 1)[1].strip() if "," in cleaned else cleaned
    return given[:1].lower()


def slugify(text: str, max_length: int = 60) -> str:
    """URL/filename-safe slug used for researcher ids."""
    folded = _NON_ALNUM.sub("-", fold_diacritics(text).lower()).strip("-")
    return folded[:max_length].strip("-")


def stable_hash(*parts: str) -> str:
    """Short deterministic hash over the given parts."""
    joined = "\x1f".join(parts)
    return hashlib.sha1(joined.encode("utf-8")).hexdigest()[:16]
