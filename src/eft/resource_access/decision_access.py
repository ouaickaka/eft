"""ResourceAccess: the AI provider (OpenCode Go or OpenRouter).

decide() / decide_many(): typed decisions (System One / Jev). extract(): field extraction from text or PDF.
write(): the free-text writer for application answers (a chat model).
Changing the model or the data-handling policy touches only this file.

Provider selection: `[ai] provider` in config (auto | opencode-go | openrouter). `auto` uses OpenCode Go when the
`opencode` secret is present (OpenCode API key from the Console: oc_sk_...), otherwise OpenRouter.

Decision cache (bronze): every answer is stored with its request, keyed by sha256 of the canonical request. An identical
request is answered from bronze without a network call. --refresh-decisions (network policy refresh_decisions) bypasses
the cache. A cache hit costs nothing, so its cost is reported as 0.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
from datetime import UTC, datetime

import httpx

from eft.resource_access import raw_store
from eft.utilities import config, http
from eft.utilities.config import read_secret, require_secret
from eft.utilities.http import Gateway

BASE_URL = "https://openrouter.ai/api/alpha"
OPENROUTER_SOURCE = "openrouter"
OPENCODE_SOURCE = "opencode"
OPENCODE_BASE = "https://opencode.ai/inference/go"
DECISION_MODEL = "typesafe/jev-1.13"
DECISION_PROVIDER = {"data_collection": "deny", "zdr": True}
EXTRACTION_MODEL = "cloudflare/clairic"
EXTRACTION_PROVIDER = {"data_collection": "deny"}
DECISION_COST_FALLBACK = 0.0
DECISION_KIND = "decision"
EXTRACTION_KIND = "extraction"
WRITER_URL = "https://openrouter.ai/api/v1/chat/completions"
WRITER_MODEL = "deepseek/deepseek-v4.1-flash-1017"
WRITER_PROVIDER = {"order": ["cloudflare", "deepinfra"], "allow_fallbacks": False, "data_collection": "deny"}
WRITER_MAX_TOKENS = 900  # room for the answer; thinking is off (WRITER_REASONING), so none of it goes on reasoning
WRITER_TEMPERATURE = 0.3
WRITER_REASONING = {"enabled": False}  # a thinking model otherwise spends the whole budget thinking and returns no text
WRITING_KIND = "writing"


def _provider() -> str:
    wanted = str(config.AI.get("provider", "auto")).lower().replace("_", "-")
    if wanted in ("opencode", "opencode-go"):
        return OPENCODE_SOURCE
    if wanted == "openrouter":
        return OPENROUTER_SOURCE
    return OPENCODE_SOURCE if read_secret("opencode") else OPENROUTER_SOURCE


def _headers(source: str, *, session: bool = False) -> dict[str, str]:
    if source == OPENCODE_SOURCE:
        headers = {"Authorization": f"Bearer {require_secret('opencode')}"}
        if session:
            headers["x-opencode-session"] = os.environ.get("EFT_OPENCODE_SESSION", "eft-session")
        return headers
    return {"Authorization": f"Bearer {require_secret('openrouter')}"}


def _decision_request(questions: dict, state: dict) -> tuple[str, str, dict]:
    source = _provider()
    if source == OPENCODE_SOURCE:
        model = str(config.AI.get("opencode_decision_model", "jev-1.14"))
        body = {"model": model, "questions": questions, "state": state}
        return source, f"{OPENCODE_BASE}/systemone/v1/systemone", body
    body = {"model": DECISION_MODEL, "provider": DECISION_PROVIDER, "questions": questions, "state": state}
    return source, f"{BASE_URL}/decisions", body


def _cost(body: dict) -> float:
    return body.get("usage", {}).get("cost", DECISION_COST_FALLBACK)


def _cached(kind: str, key: str) -> dict | None:
    """The newest recorded response for this request, or None. Bypassed by --refresh-decisions."""
    if http.policy().refresh_decisions:
        return None
    with raw_store.open_bronze() as bronze:
        found = bronze.latest(kind, key)
        if found is None:
            return None
        return json.loads(raw_store.read(found))["response"]


def _remember(kind: str, source: str, key: str, request: dict, response: dict, status: int) -> None:
    """Store the request with its answer. The file is content-addressed, so an identical answer is stored once."""
    payload = raw_store.canonical_json({"request": request, "response": response})
    raw_store.record(kind, source, payload, ext="json", fetched_at=datetime.now(UTC), status=status, request_key=key)


def decide(questions: dict, state: dict, *, timeout: float = 60, transport: httpx.BaseTransport | None = None):
    """One decision request. Returns (answers, cost in USD); a cache hit returns cost 0."""
    source, url, body = _decision_request(questions, state)
    key = raw_store.key_of(DECISION_KIND, source, body)
    cached = _cached(DECISION_KIND, key)
    if cached is not None:
        return cached["answers"], 0.0
    http.require_network(source)
    with http.sync_client(transport) as client:
        response = http.request_sync(client, "POST", url, headers=_headers(source), json=body, timeout=timeout)
    response.raise_for_status()
    answer = response.json()
    _remember(DECISION_KIND, source, key, body, answer, response.status_code)
    return answer["answers"], _cost(answer)


async def decide_many(
    gateway: Gateway, requests: list[tuple[dict, dict]], *, timeout: float = 60
) -> list[tuple[dict, float] | BaseException]:
    """Concurrent decisions, bounded by the provider host limit. Failures are returned, not raised.

    A cache hit needs neither the key nor the network, so the secret is read only for a request that is really sent.
    """

    async def one(questions: dict, state: dict) -> tuple[dict, float]:
        source, url, body = _decision_request(questions, state)
        key = raw_store.key_of(DECISION_KIND, source, body)
        cached = _cached(DECISION_KIND, key)
        if cached is not None:
            return cached["answers"], 0.0
        http.require_network(source)
        response = await gateway.request("POST", url, key=source, headers=_headers(source), json=body, timeout=timeout)
        response.raise_for_status()
        answer = response.json()
        _remember(DECISION_KIND, source, key, body, answer, response.status_code)
        return answer["answers"], _cost(answer)

    return await asyncio.gather(*(one(q, s) for q, s in requests), return_exceptions=True)


def extract(fields: dict, text: str, *, timeout: float = 60, transport: httpx.BaseTransport | None = None) -> dict:
    """Field extraction over plain text. The state must be a plain string."""
    if not isinstance(text, str):
        raise TypeError("state must be a plain string")
    if _provider() == OPENCODE_SOURCE:
        return _opencode_extract(fields, text, timeout, transport)
    body = {"model": EXTRACTION_MODEL, "provider": EXTRACTION_PROVIDER, "fields": fields, "state": text}
    return _extract_cached(body, timeout, transport)


def _opencode_extract(fields: dict, text: str, timeout: float, transport: httpx.BaseTransport | None) -> dict:
    model = str(config.AI.get("opencode_extraction_model", "deepseek-v4.1-flash"))
    instructions = (
        "Extract the requested fields from the text. Return only a JSON object with these keys: "
        + ", ".join(fields)
        + ". Use null when a field is absent."
    )
    body = {
        "model": model,
        "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": text}],
        "max_tokens": WRITER_MAX_TOKENS,
        "temperature": 0,
    }
    key = raw_store.key_of(EXTRACTION_KIND, OPENCODE_SOURCE, body)
    cached = _cached(EXTRACTION_KIND, key)
    if cached is not None:
        return cached["answers"]
    http.require_network(OPENCODE_SOURCE)
    with http.sync_client(transport) as client:
        response = http.request_sync(
            client,
            "POST",
            f"{OPENCODE_BASE}/openai/v1/chat/completions",
            headers=_headers(OPENCODE_SOURCE, session=True),
            json=body,
            timeout=timeout,
        )
    response.raise_for_status()
    content = _completion_text(response.json())
    try:
        parsed = json.loads(content.strip().removeprefix("```json").removesuffix("```").strip())
    except Exception:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    answer = {"answers": {name: {"value": parsed.get(name)} for name in fields}}
    if any(item.get("value") is not None for item in answer["answers"].values()):
        _remember(EXTRACTION_KIND, OPENCODE_SOURCE, key, body, answer, response.status_code)
    return answer["answers"]


def extract_pdf(fields: dict, pdf_bytes: bytes, *, timeout: float = 90) -> dict:
    """PDF extraction fallback. OpenRouter uses Clairic assets; OpenCode Go falls back to text-only extraction."""
    if _provider() == OPENCODE_SOURCE:
        return {name: {"value": None} for name in fields}
    body = {
        "model": EXTRACTION_MODEL,
        "provider": EXTRACTION_PROVIDER,
        "fields": fields,
        "state": "The attached PDF is the document to extract from.",
        "assets": [{"type": "pdf", "mime_type": "application/pdf", "data": base64.b64encode(pdf_bytes).decode()}],
    }
    return _extract_cached(body, timeout, None)


def _extract_cached(body: dict, timeout: float, transport: httpx.BaseTransport | None) -> dict:
    key = raw_store.key_of(EXTRACTION_KIND, OPENROUTER_SOURCE, body)
    cached = _cached(EXTRACTION_KIND, key)
    if cached is not None:
        return cached["answers"]
    http.require_network(OPENROUTER_SOURCE)
    with http.sync_client(transport) as client:
        response = http.request_sync(
            client, "POST", f"{BASE_URL}/extractions", headers=_headers(OPENROUTER_SOURCE), json=body, timeout=timeout
        )
    response.raise_for_status()
    answer = response.json()
    _remember(EXTRACTION_KIND, OPENROUTER_SOURCE, key, body, answer, response.status_code)
    return answer["answers"]


def write(prompt: str, *, timeout: float = 90, transport: httpx.BaseTransport | None = None) -> str:
    """One chat completion for a free-text application answer. Returns the model's text.

    The answer is cached in bronze like a decision: an identical prompt is answered from the recorded response, so a dry run
    and the submit that follows it send the same words. The prompt is recorded in bronze, as every request is.
    """
    source = _provider()
    if source == OPENCODE_SOURCE:
        model = str(config.AI.get("opencode_writer_model", "deepseek-v4.1-flash"))
        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": WRITER_MAX_TOKENS,
            "temperature": WRITER_TEMPERATURE,
        }
        url = f"{OPENCODE_BASE}/openai/v1/chat/completions"
        headers = _headers(source, session=True)
    else:
        body = {
            "model": WRITER_MODEL,
            "provider": WRITER_PROVIDER,
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": WRITER_MAX_TOKENS,
            "temperature": WRITER_TEMPERATURE,
            "reasoning": WRITER_REASONING,
        }
        url = WRITER_URL
        headers = _headers(source)
    key = raw_store.key_of(WRITING_KIND, source, body)
    cached = _cached(WRITING_KIND, key)
    if cached is not None:
        return _completion_text(cached)
    http.require_network(source)
    with http.sync_client(transport) as client:
        response = http.request_sync(client, "POST", url, headers=headers, json=body, timeout=timeout)
    response.raise_for_status()
    answer = response.json()
    if _completion_text(answer):  # an empty reply (cut off, refused) is not kept, or every retry would repeat it
        _remember(WRITING_KIND, source, key, body, answer, response.status_code)
    return _completion_text(answer)


def _completion_text(response: dict) -> str:
    return (response["choices"][0]["message"]["content"] or "").strip()
