"""Turning "a name or a link" into a verified researcher record."""

from .candidates import Cluster, backfill_ids, cluster_candidates, gather_candidates, seed_from_id
from .parse_input import ParsedInput, parse_input
from .update import UpdateError, UpdateResult, update_researcher

__all__ = [
    "Cluster",
    "ParsedInput",
    "UpdateError",
    "UpdateResult",
    "backfill_ids",
    "cluster_candidates",
    "gather_candidates",
    "parse_input",
    "seed_from_id",
    "update_researcher",
]
