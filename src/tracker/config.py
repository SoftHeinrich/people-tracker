"""Runtime settings, read from the environment with sane defaults.

Nothing here is secret-bearing at import time: keys are read lazily so that unit tests
and offline runs never need them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DATA_DIR = Path(__file__).resolve().parents[2] / "data"
DEFAULT_WEB_DIST = Path(__file__).resolve().parents[2] / "web" / "dist"

# Left unset, the model defaults to the best one for whichever provider is in use
# (see `llm.DEFAULT_MODELS`).


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    return int(raw) if raw and raw.strip() else default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    return float(raw) if raw and raw.strip() else default


@dataclass(slots=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("TRACKER_DATA_DIR", DEFAULT_DATA_DIR)))

    # OpenAlex and Crossref give faster, more reliable service to requests that carry a
    # contact address ("polite pool"). Not a secret; still not hardcoded.
    contact_email: str | None = field(default_factory=lambda: os.environ.get("TRACKER_CONTACT_EMAIL"))

    semantic_scholar_api_key: str | None = field(default_factory=lambda: os.environ.get("S2_API_KEY"))

    # Either provider works for identity ranking, paper verification and the chat.
    # OpenAI drives by default; OAI_KEY is accepted because that is what a lot of shells
    # already export. See `llm.resolve_provider`.
    openai_api_key: str | None = field(
        default_factory=lambda: os.environ.get("OPENAI_API_KEY") or os.environ.get("OAI_KEY") or None
    )
    anthropic_api_key: str | None = field(default_factory=lambda: os.environ.get("ANTHROPIC_API_KEY") or None)
    #: 'auto' (OpenAI first), 'openai' or 'anthropic'.
    llm_provider: str = field(default_factory=lambda: os.environ.get("TRACKER_LLM_PROVIDER", "auto"))
    #: OpenAI processing tier. 'flex' is cheaper and slower, which is the right trade for
    #: batched verification and for a chat that is waiting on the network anyway. Set it
    #: empty to send no tier at all and take the account default.
    openai_service_tier: str = field(default_factory=lambda: os.environ.get("TRACKER_OPENAI_SERVICE_TIER", "flex"))

    #: Empty means "the default model for the chosen provider".
    model: str = field(default_factory=lambda: os.environ.get("TRACKER_MODEL", ""))
    verify_batch_size: int = field(default_factory=lambda: _env_int("TRACKER_VERIFY_BATCH", 20))
    verify_confidence_floor: float = field(default_factory=lambda: _env_float("TRACKER_VERIFY_FLOOR", 0.7))

    # CORE classification. Empty means the seed table that ships with the tool; point it
    # at the CSV exported from the CORE portal to classify against the full, current list.
    core_taxonomy_path: str = field(default_factory=lambda: os.environ.get("TRACKER_CORE_TABLE", ""))
    classify_batch_size: int = field(default_factory=lambda: _env_int("TRACKER_CLASSIFY_BATCH", 20))
    classify_confidence_floor: float = field(default_factory=lambda: _env_float("TRACKER_CLASSIFY_FLOOR", 0.7))

    # Re-fetch this far behind the last watermark: source indexing lags by weeks, and
    # overlapping fetches are cheap next to missing a paper entirely.
    cursor_overlap_days: int = field(default_factory=lambda: _env_int("TRACKER_CURSOR_OVERLAP_DAYS", 90))

    # How long a finished run's records and snapshots are worth keeping. `runs/` is the
    # heavy part of the store (hundreds of MB after a handful of pulls) and only the
    # recent ones can still be resumed, so a server that pulls nightly has to forget.
    run_retention_days: int = field(default_factory=lambda: _env_int("TRACKER_RUN_RETENTION_DAYS", 30))
    #: HTTP response cache entries older than this are dropped; any pull refetches them.
    cache_ttl_days: int = field(default_factory=lambda: _env_int("TRACKER_CACHE_TTL_DAYS", 90))

    #: Built frontend assets, served by `tracker serve` at `/`. Empty means `web/dist`
    #: beside the package, which is where `npm run build` puts them.
    web_dist: str = field(default_factory=lambda: os.environ.get("TRACKER_WEB_DIST", ""))

    http_timeout_seconds: float = field(default_factory=lambda: _env_float("TRACKER_HTTP_TIMEOUT", 30.0))
    http_max_retries: int = field(default_factory=lambda: _env_int("TRACKER_HTTP_RETRIES", 4))
    stage_max_retries: int = field(default_factory=lambda: _env_int("TRACKER_STAGE_RETRIES", 2))

    @property
    def researchers_path(self) -> Path:
        return self.data_dir / "researchers.json"

    @property
    def papers_path(self) -> Path:
        return self.data_dir / "papers.jsonl"

    @property
    def quarantine_path(self) -> Path:
        return self.data_dir / "quarantine.jsonl"

    @property
    def classifications_path(self) -> Path:
        """CORE rank per paper. Its own file: classifying a paper never rewrites it."""
        return self.data_dir / "classifications.jsonl"

    @property
    def classify_quarantine_path(self) -> Path:
        return self.data_dir / "classify_quarantine.jsonl"

    @property
    def state_path(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def web_dist_path(self) -> Path:
        return Path(self.web_dist) if self.web_dist else DEFAULT_WEB_DIST

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def verdict_cache_path(self) -> Path:
        return self.data_dir / "cache" / "verdicts.json"

    @property
    def tool_audit_path(self) -> Path:
        """Append-only record of every tool call the agent made."""
        return self.data_dir / "tool_audit.jsonl"

    def user_agent(self) -> str:
        from . import __version__

        base = f"people-tracker/{__version__}"
        return f"{base} (mailto:{self.contact_email})" if self.contact_email else base

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)


def load_settings() -> Settings:
    return Settings()
