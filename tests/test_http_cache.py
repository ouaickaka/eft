"""HTTP discovery cache: revalidate with ETag/Last-Modified and replay cached bodies on 304."""

from __future__ import annotations

import httpx

from eft.utilities import http


def test_gateway_revalidates_with_etag_and_replays_cached_body(data_dir):
    calls = []

    def handler(request):
        calls.append(request.headers.get("if-none-match"))
        if request.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304, request=request)
        return httpx.Response(200, headers={"etag": '"v1"', "content-type": "application/json"}, json={"ok": True}, request=request)

    transport = httpx.MockTransport(handler)

    async def fetch(gateway):
        return await gateway.request("GET", "https://jobs.example.test/search", key="adzuna", params={"q": "ai"})

    first = http.run(fetch, transport=transport)
    second = http.run(fetch, transport=transport)
    assert first.status_code == 200 and first.json() == {"ok": True}
    assert second.status_code == 200 and second.json() == {"ok": True}
    assert calls == [None, '"v1"']
