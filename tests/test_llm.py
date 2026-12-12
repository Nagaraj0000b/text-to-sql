"""Unit tests for app.llm.LLMClient using httpx.MockTransport."""

from __future__ import annotations

import json
import logging

import httpx
import pytest

from app.llm import (
    DEFAULT_CONNECT_TIMEOUT_S,
    DEFAULT_READ_TIMEOUT_S,
    LLMBadOutput,
    LLMClient,
    LLMRequestError,
)


def _ok_response(
    content: str = "SELECT 1 LIMIT 1",
    usage: dict[str, int] | None = None,
) -> httpx.Response:
    body: dict[str, object] = {
        "id": "chatcmpl-test",
        "choices": [{"index": 0, "message": {"role": "assistant", "content": content}}],
    }
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body)


def test_chat_success_and_request_shape():
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return _ok_response("SELECT COUNT(*) FROM trips LIMIT 1")

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    llm = LLMClient(
        base_url="https://api.example.com/v1/",
        api_key="sk-secret",
        model="gpt-test",
        client=http_client,
    )

    result = llm.chat([{"role": "user", "content": "How many trips?"}])
    assert result == "SELECT COUNT(*) FROM trips LIMIT 1"
    assert captured["url"] == "https://api.example.com/v1/chat/completions"
    assert captured["auth"] == "Bearer sk-secret"
    assert captured["body"] == {
        "model": "gpt-test",
        "messages": [{"role": "user", "content": "How many trips?"}],
    }


def test_chat_retries_on_500_then_succeeds():
    attempts = 0
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            return httpx.Response(500, text="Internal Server Error")
        return _ok_response("SELECT 42 LIMIT 1")

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    llm = LLMClient(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-test",
        client=http_client,
        backoff_base=0.25,
        sleep_fn=delays.append,
    )

    assert llm.chat([{"role": "user", "content": "hi"}]) == "SELECT 42 LIMIT 1"
    assert attempts == 3
    assert delays == [0.25, 0.5]


def test_chat_retries_on_429_and_network_error():
    attempts = 0
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("connection reset", request=request)
        if attempts == 2:
            return httpx.Response(429, text="rate limited")
        return _ok_response("ok")

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    llm = LLMClient(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-test",
        client=http_client,
        backoff_base=1.0,
        sleep_fn=delays.append,
    )

    assert llm.chat([{"role": "user", "content": "hi"}]) == "ok"
    assert attempts == 3
    assert delays == [1.0, 2.0]


def test_chat_raises_after_repeated_500_failures():
    attempts = 0
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503, text="Service Unavailable")

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    llm = LLMClient(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-test",
        client=http_client,
        max_retries=3,
        backoff_base=0.1,
        sleep_fn=delays.append,
    )

    with pytest.raises(LLMRequestError, match="503"):
        llm.chat([{"role": "user", "content": "hi"}])

    # 1 initial attempt + 3 retries = 4 total attempts.
    assert attempts == 4
    assert len(delays) == 3


def test_chat_does_not_retry_on_400():
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(400, text="Bad Request")

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    llm = LLMClient(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-test",
        client=http_client,
        sleep_fn=lambda _: None,
    )

    with pytest.raises(LLMRequestError, match="400"):
        llm.chat([{"role": "user", "content": "hi"}])

    assert attempts == 1


def test_chat_json_parses_json_and_sets_response_format():
    captured_body: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_body.update(json.loads(request.content.decode("utf-8")))
        return _ok_response('{"ambiguous": false, "reason": "clear"}')

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    llm = LLMClient(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-test",
        client=http_client,
    )

    parsed = llm.chat_json([{"role": "user", "content": "classify"}])
    assert parsed == {"ambiguous": False, "reason": "clear"}
    assert captured_body["response_format"] == {"type": "json_object"}


def test_chat_json_strips_markdown_fences():
    def handler(request: httpx.Request) -> httpx.Response:
        return _ok_response('```json\n{"ok": true}\n```')

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    llm = LLMClient(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-test",
        client=http_client,
    )

    assert llm.chat_json([{"role": "user", "content": "hi"}]) == {"ok": True}


@pytest.mark.parametrize("bad_content", ["not json at all", "[1, 2, 3]", ""])
def test_chat_json_raises_llm_bad_output_on_invalid_json(bad_content: str):
    def handler(request: httpx.Request) -> httpx.Response:
        return _ok_response(bad_content)

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    llm = LLMClient(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-test",
        client=http_client,
    )

    with pytest.raises(LLMBadOutput):
        llm.chat_json([{"role": "user", "content": "hi"}])


def test_chat_logs_token_usage(caplog: pytest.LogCaptureFixture):
    def handler(request: httpx.Request) -> httpx.Response:
        return _ok_response(
            "SELECT 1 LIMIT 1",
            usage={"prompt_tokens": 120, "completion_tokens": 15, "total_tokens": 135},
        )

    http_client = httpx.Client(transport=httpx.MockTransport(handler))
    llm = LLMClient(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-test",
        client=http_client,
    )

    with caplog.at_level(logging.INFO, logger="app.llm"):
        llm.chat([{"role": "user", "content": "hi"}])

    assert any(
        "prompt_tokens=120" in rec.message
        and "completion_tokens=15" in rec.message
        and "total_tokens=135" in rec.message
        for rec in caplog.records
    )


def test_default_timeouts_configured():
    with LLMClient(
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        model="gpt-test",
    ) as llm:
        assert llm._client.timeout.connect == DEFAULT_CONNECT_TIMEOUT_S
        assert llm._client.timeout.read == DEFAULT_READ_TIMEOUT_S
