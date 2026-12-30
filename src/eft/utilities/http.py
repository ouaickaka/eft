"""Shared HTTP for every resource: one httpx configuration, a bounded async gateway and retries with backoff.

truststore is injected here, once. Every TLS connection in the process (httpx, imaplib, ...) then trusts the operating
system's certificate store (macOS keychain, Windows store, system bundle on Linux), which matters behind corporate
TLS interception.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

import httpx
import truststore

from eft.contracts import OfflineError
from eft.utilities import config

log = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRIES = 3
MAX_BACKOFF_SECONDS = 60.0
DEFAULT_HOST_LIMIT = 4
# Concurrency cap per host key. LinkedIn is deliberately low: its logged-out search is the most fragile source.
# hn (Algolia's public HN API) and yc (ycombinator.com) are one request at a time and paced by their adapters.
HOST_LIMITS = {
    "linkedin": 2,
    "adzuna": 4,
    "reed": 4,
    "jooble": 4,
    "adzuna_apply": 1,  # following an aggregator's apply link: one at a time, paced by the caller
    "jooble_apply": 1,
    "employer": 4,
    "boards": 8,
    "openrouter": 8,
    "opencode": 8,
    "hn": 1,
    "yc": 1,
    "whiteboards": 1,  # the community list on GitHub
    "careers": 4,  # one careers page each of companies on that list
}
# Sent by the adapters of sources that publish a public API or public pages: say who is asking, rather than look like a browser.
POLITE_USER_AGENT = f"eft/0.1 (personal job-search script; contact {config.PROFILE_FIELDS['email']})"

_trust_store_injected = False


def inject_trust_store() -> None:
    """Use the OS trust store for every TLS connection. Idempotent."""
    global _trust_store_injected
    if not _trust_store_injected:
        truststore.inject_into_ssl()
        _trust_store_injected = True


inject_trust_store()


@dataclass(frozen=True)
class Policy:
    """How this run may reach the network. The default is online, with decisions served from bronze when identical.

    offline:           refuse every outbound call except the keys in `allow` (rebuild runs offline).
    allow:             source keys that may still be called while offline (e.g. 'openrouter' with --refresh-decisions).
    refresh_decisions: ignore the bronze decision cache and ask the provider again.
    """

    offline: bool = False
    allow: frozenset[str] = frozenset()
    refresh_decisions: bool = False


_policy = Policy()


def policy() -> Policy:
    return _policy


@contextmanager
def use_policy(new: Policy) -> Iterator[Policy]:
    """Run a block under another network policy, then restore the previous one."""
    global _policy
    previous, _policy = _policy, new
    try:
        yield new
    finally:
        _policy = previous


def require_network(key: str) -> None:
    """Raise OfflineError when the current policy forbids calling `key`. Every outbound call names its key."""
    if _policy.offline and key not in _policy.allow:
        raise OfflineError(f"offline run: '{key}' is not called (rebuild reads bronze; see docs/architecture.md)")


def nap(seconds: float) -> None:
    """Blocking pause (sync retries). A function so tests can replace it."""
    time.sleep(seconds)


async def pause(seconds: float) -> None:
    """Async pause (gateway retries and pacing). A function so tests can replace it."""
    await asyncio.sleep(seconds)


def _client_options(transport: httpx.BaseTransport | httpx.AsyncBaseTransport | None) -> dict:
    options: dict = {"headers": {"User-Agent": USER_AGENT}, "timeout": TIMEOUT, "follow_redirects": True, "http2": True}
    if transport is not None:
        options["transport"] = transport
    return options


def sync_client(transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(**_client_options(transport))


def retry_delay(response: httpx.Response | None, attempt: int) -> float:
    """Honour a numeric Retry-After header, otherwise exponential backoff capped at MAX_BACKOFF_SECONDS."""
    if response is not None:
        header = response.headers.get("Retry-After", "")
        if header.isdigit():
            return min(float(header), MAX_BACKOFF_SECONDS)
    return min(2.0**attempt, MAX_BACKOFF_SECONDS)


def should_retry(method: str, status: int, attempt: int, retries: int) -> bool:
    if attempt >= retries or status not in RETRY_STATUSES:
        return False
    # A POST that failed with 5xx may already have been processed (and billed). Only 429 is safe to resend.
    return method.upper() != "POST" or status == 429


def request_sync(client: httpx.Client, method: str, url: str, *, retries: int = MAX_RETRIES, **kwargs) -> httpx.Response:
    attempt = 0
    while True:
        try:
            response = client.request(method, url, **kwargs)
        except httpx.TransportError:
            if method.upper() != "GET" or attempt >= retries:
                raise
            nap(retry_delay(None, attempt))
            attempt += 1
            continue
        if not should_retry(method, response.status_code, attempt, retries):
            return response
        nap(retry_delay(response, attempt))
        attempt += 1


_CACHE_HEADERS = ("content-type", "etag", "last-modified", "cache-control")


def _cache_key(method: str, url: str, params: object, content: object) -> str:
    payload = json.dumps([method.upper(), url, params, None if content is None else str(content)], sort_keys=True, default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


def _cache_path(key: str):
    return config.DATA_DIR / "http_cache" / f"{key}.json"


def _load_cache(key: str) -> dict | None:
    path = _cache_path(key)
    try:
        return json.loads(path.read_text())
    except Exception:
        return None


def _save_cache(key: str, response: httpx.Response) -> None:
    if response.status_code != 200 or len(response.content) > 2_000_000:
        return
    headers = {name: response.headers[name] for name in _CACHE_HEADERS if name in response.headers}
    if not headers:
        return
    cache_control = headers.get("cache-control", "")
    max_age = 0
    for part in cache_control.split(","):
        part = part.strip()
        if part.startswith("max-age="):
            try:
                max_age = int(part.split("=", 1)[1])
            except ValueError:
                pass
    entry = {
        "status": response.status_code,
        "headers": headers,
        "body": base64.b64encode(response.content).decode("ascii"),
        "expires_at": time.time() + max_age if max_age > 0 else 0,
    }
    path = _cache_path(key)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entry))
    except OSError:
        pass


def _replay(request: httpx.Request, entry: dict) -> httpx.Response:
    return httpx.Response(
        int(entry.get("status", 200)),
        content=base64.b64decode(entry.get("body", "")),
        headers=entry.get("headers") or {},
        request=request,
    )


class Gateway:
    """Async HTTP with one client, a concurrency cap per host key and retries on 429/5xx."""

    def __init__(
        self,
        limits: dict[str, int] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._limits = dict(HOST_LIMITS if limits is None else limits)
        self._transport = transport
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> Gateway:
        self._client = httpx.AsyncClient(**_client_options(self._transport))
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._client is not None:
            await self._client.aclose()

    def _semaphore(self, key: str) -> asyncio.Semaphore:
        if key not in self._semaphores:
            self._semaphores[key] = asyncio.Semaphore(self._limits.get(key, DEFAULT_HOST_LIMIT))
        return self._semaphores[key]

    async def request(
        self,
        method: str,
        url: str,
        *,
        key: str,
        retries: int = MAX_RETRIES,
        pause_after: float = 0.0,
        **kwargs,
    ) -> httpx.Response:
        """`pause_after` keeps the slot for a while after the call, for sources that need spacing."""
        if self._client is None:
            raise RuntimeError("Gateway used outside 'async with'")
        require_network(key)
        attempt = 0
        while True:
            response: httpx.Response | None = None
            cache_key = _cache_key(method, url, kwargs.get("params"), kwargs.get("json")) if method.upper() == "GET" else None
            cached = _load_cache(cache_key) if cache_key else None
            request_headers = dict(kwargs.get("headers") or {})
            if cached:
                if float(cached.get("expires_at", 0)) > time.time():
                    if pause_after:
                        await pause(pause_after)
                    return _replay(httpx.Request(method, url), cached)
                if cached.get("headers", {}).get("etag"):
                    request_headers.setdefault("If-None-Match", cached["headers"]["etag"])
                if cached.get("headers", {}).get("last-modified"):
                    request_headers.setdefault("If-Modified-Since", cached["headers"]["last-modified"])
            async with self._semaphore(key):
                try:
                    response = await self._client.request(method, url, **{**kwargs, "headers": request_headers or None})
                except httpx.TransportError:
                    if method.upper() != "GET" or attempt >= retries:
                        raise
                if pause_after:
                    await pause(pause_after)
            if cache_key and cached and response.status_code == 304:
                return _replay(httpx.Request(method, url), cached)
            if cache_key and response.status_code == 200:
                _save_cache(cache_key, response)
            if response is None:
                await pause(retry_delay(None, attempt))
                attempt += 1
                continue
            if not should_retry(method, response.status_code, attempt, retries):
                return response
            log.info("%s %s -> HTTP %s, retrying", method, key, response.status_code)
            await pause(retry_delay(response, attempt))
            attempt += 1


def run[T](fn: Callable[[Gateway], Awaitable[T]], *, transport: httpx.AsyncBaseTransport | None = None) -> T:
    """Run one async use of the gateway from synchronous code (managers call this)."""

    async def main() -> T:
        async with Gateway(transport=transport) as gateway:
            return await fn(gateway)

    return asyncio.run(main())
