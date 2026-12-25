"""Test-only HTTP doubles for the real OpenAI-compatible gateway client.

This module is imported only by tests. It never lives in services/ or packages/
and never ships in the runtime: the production client keeps talking to a real
provider endpoint, and these doubles only stand in for the socket via
``httpx.MockTransport`` so serialization, SSE parsing, retries, and error
paths are exercised offline with zero network egress.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx

from services.gateway.client import LiteLLMClient

TEST_BASE_URL = "http://127.0.0.1:1/v1"
TEST_API_KEY = "test-key-not-real"


def chat_response(
    content: str | None,
    *,
    model: str = "test-model",
    provider: str = "custom",
    usage: dict[str, int] | None = None,
) -> httpx.Response:
    """A realistic OpenAI-compatible chat completion JSON response."""
    payload: dict[str, Any] = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": usage or {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
    }
    if provider:
        payload["provider"] = provider
    return httpx.Response(200, json=payload)


def sse_response(
    chunks: list[str],
    *,
    model: str = "test-model",
) -> httpx.Response:
    """A streamed OpenAI-compatible SSE response with a final [DONE]."""
    lines: list[str] = []
    total = len(chunks)
    for index, chunk in enumerate(chunks):
        payload = {
            "id": "chatcmpl-test",
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": chunk},
                    "finish_reason": "stop" if index == total - 1 else None,
                }
            ],
        }
        lines.append("data: " + json.dumps(payload))
    lines.append("data: [DONE]")
    return httpx.Response(
        200,
        text="\n\n".join(lines) + "\n\n",
        headers={"content-type": "text/event-stream"},
    )


def malformed_json_response() -> httpx.Response:
    """HTTP 200 with a body that is not JSON, as a broken upstream would send."""
    return httpx.Response(200, text="this is not json", headers={"content-type": "application/json"})


def null_content_response(model: str = "test-model") -> httpx.Response:
    """HTTP 200 with a well-formed envelope but null content (provider bug)."""
    return chat_response(None, model=model)


def unauthorized_response() -> httpx.Response:
    return httpx.Response(401, json={"error": {"message": "invalid key"}})


def rate_limited_response() -> httpx.Response:
    return httpx.Response(429, json={"error": {"message": "slow down"}})


def timeout_handler() -> Callable[[httpx.Request], httpx.Response]:
    """Simulates an upstream read timeout."""
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated upstream read timeout", request=request)

    return handler


def handler_for(
    chat: httpx.Response | Callable[[httpx.Request], httpx.Response],
    stream: httpx.Response | Callable[[httpx.Request], httpx.Response] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Route unary and streaming requests to different canned responses."""

    def handler(request: httpx.Request) -> httpx.Response:
        wants_stream = "text/event-stream" in request.headers.get("accept", "")
        if wants_stream:
            if stream is None:
                raise AssertionError("stream requested but no stream response configured")
            return stream(request) if callable(stream) else stream
        return chat(request) if callable(chat) else chat

    return handler


def mock_client(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    base_url: str = TEST_BASE_URL,
    api_key: str = TEST_API_KEY,
) -> LiteLLMClient:
    """A real LiteLLMClient whose only transport is an in-process MockTransport."""
    return LiteLLMClient(
        base_url=base_url,
        allow_private_provider_urls=True,
        transport=httpx.MockTransport(handler),
    )


def unary_client(content: str | None, **kwargs: Any) -> LiteLLMClient:
    return mock_client(handler_for(chat_response(content, **kwargs)))


def streaming_client(chunks: list[str], **kwargs: Any) -> LiteLLMClient:
    return mock_client(
        handler_for(
            chat_response("".join(chunks), **kwargs),
            sse_response(chunks, **kwargs),
        )
    )


async def collect_stream(client: LiteLLMClient, **kwargs: Any) -> list[str]:
    pieces: list[str] = []
    async for piece in client.chat_completion_stream(**kwargs):
        pieces.append(piece)
    return pieces