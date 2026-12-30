"""OpenCode Go provider: System One decisions, chat writer and JSON extraction."""

from __future__ import annotations

import json

import httpx

from eft.resource_access import decision_access


def test_opencode_go_uses_go_systemone_for_decisions(secrets):
    secrets("opencode", "oc_sk_test\n")
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"answers": {"urgent": {"type": "noul", "noul": 0.9}}, "usage": {"cost": 0}})

    answers, _cost = decision_access.decide(
        {"urgent": {"type": "noul", "instructions": "Urgent?"}},
        "My payment failed.",
        transport=httpx.MockTransport(handler),
    )
    assert answers == {"urgent": {"type": "noul", "noul": 0.9}}
    assert seen["url"] == "https://opencode.ai/inference/go/systemone/v1/systemone"
    assert seen["headers"]["authorization"] == "Bearer oc_sk_test"
    assert seen["body"]["model"] == "jev-1.14"
    assert "provider" not in seen["body"] and "questions" in seen["body"]


def test_opencode_go_writer_uses_chat_completions_with_session_header(secrets):
    secrets("opencode", "oc_sk_test\n")
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "<answer>Done.</answer>"}}]})

    text = decision_access.write("Write an answer.", transport=httpx.MockTransport(handler))
    assert text == "<answer>Done.</answer>"
    assert seen["url"] == "https://opencode.ai/inference/go/openai/v1/chat/completions"
    assert seen["headers"]["authorization"] == "Bearer oc_sk_test"
    assert seen["headers"]["x-opencode-session"]
    assert seen["body"]["model"] == "deepseek-v4.1-flash"
    assert "provider" not in seen["body"]


def test_opencode_go_extraction_uses_chat_json(secrets):
    secrets("opencode", "oc_sk_test\n")

    def handler(request):
        body = json.loads(request.content)
        assert body["model"] == "deepseek-v4.1-flash"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"company": "Acme", "role": "AI Engineer"}'}}]},
        )

    result = decision_access.extract(
        {"company": {"type": "text"}, "role": {"type": "text"}},
        "Acme is hiring an AI Engineer.",
        transport=httpx.MockTransport(handler),
    )
    assert result == {"company": {"value": "Acme"}, "role": {"value": "AI Engineer"}}
