"""One shared HTTP client for every adapter: polite, retrying, cached.

* **Polite** — a per-host minimum interval between requests, and a `User-Agent`
  carrying the configured contact address (OpenAlex and Crossref route those requests
  to a faster pool).
* **Retrying** — 429 and 5xx are retried with exponential backoff, honouring
  `Retry-After`. Exhausting the budget raises `TransientError`, which the workflow
  engine retries at stage level before giving up.
* **Cached** — successful GETs land in `data/cache/` keyed by URL and params, so
  re-runs, `--dry-run`, and test recordings cost nothing.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from ..config import Settings
from ..workflow.engine import TransientError

RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


class HttpError(RuntimeError):
    """Non-retryable HTTP failure (4xx other than rate limiting)."""

    def __init__(self, status: int, url: str, body: str) -> None:
        super().__init__(f"HTTP {status} for {url}: {body[:200]}")
        self.status = status
        self.url = url


def _cache_key(url: str, params: Mapping[str, Any] | None, data: Mapping[str, Any] | None = None) -> str:
    canonical = url + "?" + json.dumps(dict(sorted((params or {}).items())), sort_keys=True, default=str)
    if data:
        canonical += "#" + json.dumps(dict(sorted(data.items())), sort_keys=True, default=str)
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()


class HttpClient:
    def __init__(
        self,
        settings: Settings,
        *,
        min_interval: float = 0.15,
        cache_ttl: timedelta = timedelta(days=1),
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.settings = settings
        self.min_interval = min_interval
        self.cache_ttl = cache_ttl
        self._sleep = sleep
        self._last_request: dict[str, float] = {}
        self._client = client or httpx.Client(
            timeout=settings.http_timeout_seconds,
            follow_redirects=True,
            headers={
                "User-Agent": settings.user_agent(),
                # Some APIs stream large brotli bodies that the decoder chokes on mid-page;
                # gzip is universally supported and costs nothing here.
                "Accept-Encoding": "gzip, deflate",
            },
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> HttpClient:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- cache ------------------------------------------------------------------

    def _cache_path(self, key: str) -> Path:
        return self.settings.cache_dir / f"{key}.json"

    def _cache_read(self, key: str, ttl: timedelta) -> str | None:
        if ttl <= timedelta(0):
            return None
        path = self._cache_path(key)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            fetched_at = datetime.fromisoformat(payload["fetched_at"])
        except (json.JSONDecodeError, KeyError, ValueError):
            return None
        if datetime.now(timezone.utc) - fetched_at > ttl:
            return None
        return payload.get("body")

    def _cache_write(self, key: str, body: str) -> None:
        self.settings.cache_dir.mkdir(parents=True, exist_ok=True)
        payload = {"fetched_at": datetime.now(timezone.utc).isoformat(), "body": body}
        self._cache_path(key).write_text(json.dumps(payload), encoding="utf-8")

    # -- requests ---------------------------------------------------------------

    def _throttle(self, url: str, min_interval: float | None = None) -> None:
        host = httpx.URL(url).host or ""
        interval = self.min_interval if min_interval is None else min_interval
        last = self._last_request.get(host)
        if last is not None:
            wait = interval - (time.monotonic() - last)
            if wait > 0:
                self._sleep(wait)
        self._last_request[host] = time.monotonic()

    def get_text(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        cache_ttl: timedelta | None = None,
        min_interval: float | None = None,
    ) -> str:
        ttl = self.cache_ttl if cache_ttl is None else cache_ttl
        key = _cache_key(url, params)
        cached = self._cache_read(key, ttl)
        if cached is not None:
            return cached

        attempt = 0
        while True:
            attempt += 1
            self._throttle(url, min_interval)
            try:
                response = self._client.get(url, params=dict(params or {}), headers=dict(headers or {}))
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                # A dropped connection is how some hosts (DBLP) express a rate limit, so
                # it is retried with backoff rather than treated as a hard failure.
                if attempt > self.settings.http_max_retries:
                    raise TransientError(f"{type(exc).__name__} after {attempt} attempts: {url}: {exc}") from exc
                self._sleep(self._backoff(attempt))
                continue
            except httpx.HTTPError as exc:
                raise TransientError(f"transport error for {url}: {exc}") from exc

            if response.status_code in RETRY_STATUS:
                if attempt > self.settings.http_max_retries:
                    raise TransientError(f"HTTP {response.status_code} after {attempt} attempts: {url}")
                self._sleep(self._retry_after(response, attempt))
                continue
            if response.status_code >= 400:
                raise HttpError(response.status_code, url, response.text)

            body = response.text
            if ttl > timedelta(0):
                self._cache_write(key, body)
            return body

    def get_json(
        self,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        cache_ttl: timedelta | None = None,
        min_interval: float | None = None,
    ) -> Any:
        body = self.get_text(url, params=params, headers=headers, cache_ttl=cache_ttl, min_interval=min_interval)
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise TransientError(f"malformed JSON from {url}: {exc}") from exc

    def post_json(
        self,
        url: str,
        *,
        data: Mapping[str, Any],
        headers: Mapping[str, str] | None = None,
        cache_ttl: timedelta | None = None,
        min_interval: float | None = None,
    ) -> Any:
        """POST a form and decode JSON.

        Some repositories only expose a query endpoint over POST. The request is cached
        on its body just as GETs are cached on their query string — these queries are
        idempotent reads, whatever the verb says.
        """
        ttl = self.cache_ttl if cache_ttl is None else cache_ttl
        key = _cache_key(url, None, data)
        cached = self._cache_read(key, ttl)
        if cached is None:
            cached = self._post_text(url, data, headers, min_interval)
            if ttl > timedelta(0):
                self._cache_write(key, cached)
        try:
            return json.loads(cached)
        except json.JSONDecodeError as exc:
            raise TransientError(f"malformed JSON from {url}: {exc}") from exc

    def _post_text(
        self,
        url: str,
        data: Mapping[str, Any],
        headers: Mapping[str, str] | None,
        min_interval: float | None,
    ) -> str:
        attempt = 0
        while True:
            attempt += 1
            self._throttle(url, min_interval)
            try:
                response = self._client.post(url, data=dict(data), headers=dict(headers or {}))
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt > self.settings.http_max_retries:
                    raise TransientError(f"{type(exc).__name__} after {attempt} attempts: {url}: {exc}") from exc
                self._sleep(self._backoff(attempt))
                continue
            except httpx.HTTPError as exc:
                raise TransientError(f"transport error for {url}: {exc}") from exc

            if response.status_code in RETRY_STATUS:
                if attempt > self.settings.http_max_retries:
                    raise TransientError(f"HTTP {response.status_code} after {attempt} attempts: {url}")
                self._sleep(self._retry_after(response, attempt))
                continue
            if response.status_code >= 400:
                raise HttpError(response.status_code, url, response.text)
            return response.text

    def _backoff(self, attempt: int) -> float:
        return min(2.0 ** (attempt - 1), 30.0)

    def _retry_after(self, response: httpx.Response, attempt: int) -> float:
        raw = response.headers.get("Retry-After")
        if raw:
            try:
                return min(float(raw), 60.0)
            except ValueError:
                pass
        return self._backoff(attempt)
