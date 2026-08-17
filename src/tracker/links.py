"""Where a tracked identity can be seen on the web.

The store keeps ids because that is what the pull needs. A person reading a record wants
the page: to check that `A5044249922` really is that Bernhard Beckert, to send a
colleague the DBLP list, to open the institutional publication list the reporting is
based on. Building those URLs is pure string work over ids the record already holds, so
it lives here rather than being pasted into every renderer.

Ids stay canonical in the store; only this module knows what a URL for one looks like.
"""

from __future__ import annotations

from urllib.parse import quote

from .models import Researcher
from .sources.kitopen import KIT_ORGANISATION

#: The institutional publication list, in the shape the KiKIT bibliography generator uses:
#: the contributor filter is a nested list of [organisation ids, person ids].
KITOPEN_LIST = (
    "https://publikationen.bibliothek.kit.edu/publikationslisten/"
    "?referencing=all&external_publications=all&lang=en&format=html"
    "&style=kit-3lines-title_b-authors-other&consider_suborganizations=true"
    "&contributors={filter}"
)


def profile_links(researcher: Researcher) -> dict[str, str]:
    """Every web page this identity is known at, keyed by source.

    Only ids the record actually holds produce a link — an empty value is a gap in the
    record, and inventing a plausible URL for it would hide that.
    """
    ids = researcher.ids
    links: dict[str, str] = {}

    if ids.orcid:
        links["orcid"] = f"https://orcid.org/{ids.orcid}"
    if ids.openalex:
        links["openalex"] = f"https://openalex.org/{ids.openalex}"
    if ids.semantic_scholar:
        links["semantic_scholar"] = f"https://www.semanticscholar.org/author/{ids.semantic_scholar}"
    if ids.dblp:
        links["dblp"] = f"https://dblp.org/pid/{ids.dblp}"
    if ids.kitopen:
        contributor_filter = quote(f'[[["{KIT_ORGANISATION}"],["{ids.kitopen}"]]]', safe="")
        links["kitopen"] = KITOPEN_LIST.format(filter=contributor_filter)
    if ids.arxiv_author_query:
        # arXiv has no author pages, only an author search over the name.
        links["arxiv"] = "https://arxiv.org/search/?searchtype=author&query=" + quote(ids.arxiv_author_query)
    if ids.google_scholar:
        links["google_scholar"] = f"https://scholar.google.com/citations?user={ids.google_scholar}"
    if researcher.homepage:
        links["homepage"] = researcher.homepage
    return links


def missing_ids(researcher: Researcher) -> list[str]:
    """Which of the ids worth having this record still lacks.

    `google_scholar` is not here: nothing pulls from it, so its absence is not a gap.
    """
    ids = researcher.ids
    wanted = ("orcid", "openalex", "semantic_scholar", "dblp", "kitopen", "arxiv_author_query")
    return [name for name in wanted if not getattr(ids, name, None)]
