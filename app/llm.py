"""OpenAI-compatible LLM client built on httpx.

Provides ``LLMClient`` with connect/read timeouts, exponential-backoff retries
on transient failures (network errors, HTTP 429, and HTTP 5xx), structured
token-usage logging, and an injectable ``httpx.Client`` for deterministic
unit testing.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any, Self

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT_S = 10.0
DEFAULT_READ_TIMEOUT_S = 120.0
DEFAULT_WRITE_TIMEOUT_S = 30.0
DEFAULT_POOL_TIMEOUT_S = 10.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_BASE_S = 0.5

_CODE_FENCE_RE = re.compile(
    r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$",
    re.DOTALL | re.IGNORECASE,
)


class LLMError(Exception):
    """Base exception for LLM client failures."""


class LLMBadOutput(LLMError):
    """Raised when the LLM returns malformed, empty, or non-JSON output."""


class LLMRequestError(LLMError):
    """Raised when an HTTP or transport request to the LLM provider fails."""


def _is_retryable_status(status_code: int) -> bool:
    """Return True if an HTTP status code represents a transient failure."""
    return status_code == 429 or 500 <= status_code < 600


class LLMClient:
    """Synchronous OpenAI-compatible chat completions client over ``httpx``.

    Parameters
    ----------
    base_url:
        Base URL of the OpenAI-compatible API (e.g. ``https://api.example.com/v1``).
    api_key:
        Bearer token sent in the ``Authorization`` header. Never logged.
    model:
        Model identifier passed in the ``model`` field of the request body.
    client:
        Optional pre-configured ``httpx.Client`` (for testing or connection
        pooling). When omitted, the instance creates and owns its own client
        with 10s connect and 120s read timeouts.
    max_retries:
        Number of retry attempts after an initial transient failure
        (network error, HTTP 429, or HTTP 5xx). Defaults to 3.
    backoff_base:
        Base delay in seconds for exponential backoff (``backoff_base * 2**attempt``).
    sleep_fn:
        Sleep callable used between retries; injectable for fast unit tests.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        *,
        client: httpx.Client | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base: float = DEFAULT_BACKOFF_BASE_S,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if not base_url or not base_url.strip():
            raise ValueError("base_url must be a non-empty string")
        if not model or not model.strip():
            raise ValueError("model must be a non-empty string")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")

        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self._sleep = sleep_fn

        self._owns_client = client is None
        self._client = client or httpx.Client(
            timeout=httpx.Timeout(
                connect=DEFAULT_CONNECT_TIMEOUT_S,
                read=DEFAULT_READ_TIMEOUT_S,
                write=DEFAULT_WRITE_TIMEOUT_S,
                pool=DEFAULT_POOL_TIMEOUT_S,
            )
        )

    @classmethod
    def from_settings(cls, *, client: httpx.Client | None = None) -> LLMClient:
        """Build an ``LLMClient`` from application settings (``.env``)."""
        settings = get_settings()
        return cls(
            base_url=settings.LLM_BASE_URL,
            api_key=settings.LLM_API_KEY,
            model=settings.LLM_MODEL,
            client=client,
        )

    def close(self) -> None:
        """Close the underlying ``httpx.Client`` if owned by this instance."""
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _endpoint(self) -> str:
        return f"{self.base_url}/chat/completions"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _log_usage(self, payload: dict[str, Any]) -> None:
        """Log token usage from an OpenAI-compatible response payload."""
        usage = payload.get("usage")
        if not isinstance(usage, dict):
            return
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        total_tokens = usage.get("total_tokens")
        logger.info(
            "LLM usage model=%s prompt_tokens=%s completion_tokens=%s total_tokens=%s",
            self.model,
            prompt_tokens,
            completion_tokens,
            total_tokens,
        )

    def _post_with_retry(self, body: dict[str, Any]) -> dict[str, Any]:
        """POST ``body`` to ``/chat/completions`` with exponential-backoff retries.

        Retries up to ``self.max_retries`` times on ``httpx.TransportError``,
        HTTP 429, and HTTP 5xx. Non-retryable 4xx responses fail immediately.
        """
        url = self._endpoint()
        headers = self._headers()
        last_exc: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                response = self._client.post(url, json=body, headers=headers)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    delay = self.backoff_base * (2**attempt)
                    logger.warning(
                        "LLM transport error (%s), retrying attempt %d/%d in %.2fs",
                        exc,
                        attempt + 1,
                        self.max_retries,
                        delay,
                    )
                    self._sleep(delay)
                    continue
                raise LLMRequestError(
                    f"LLM request failed after {self.max_retries + 1} attempts: {exc}"
                ) from exc

            if _is_retryable_status(response.status_code):
                last_exc = LLMRequestError(
                    f"LLM HTTP {response.status_code}: {response.text[:200]}"
                )
                if attempt < self.max_retries:
                    delay = self.backoff_base * (2**attempt)
                    logger.warning(
                        "LLM HTTP %d, retrying attempt %d/%d in %.2fs",
                        response.status_code,
                        attempt + 1,
                        self.max_retries,
                        delay,
                    )
                    self._sleep(delay)
                    continue
                raise last_exc

            if response.status_code >= 400:
                raise LLMRequestError(
                    f"LLM HTTP {response.status_code}: {response.text[:200]}"
                )

            try:
                data = response.json()
            except ValueError as exc:
                raise LLMBadOutput(f"LLM returned invalid JSON body: {exc}") from exc

            if not isinstance(data, dict):
                raise LLMBadOutput("LLM response body must be a JSON object")
            return data

        raise LLMRequestError(f"LLM request failed: {last_exc}")

    def chat(self, messages: list[dict[str, str]], json_mode: bool = False) -> str:
        """Send a chat completion request and return the assistant message text.

        Parameters
        ----------
        messages:
            Non-empty list of ``{"role": ..., "content": ...}`` dicts.
        json_mode:
            When ``True``, includes ``response_format={"type": "json_object"}``
            in the request payload.

        Returns
        -------
        str
            The text content of ``choices[0].message.content``.

        Raises
        ------
        ValueError
            If ``messages`` is empty.
        LLMRequestError
            On transport errors or HTTP error responses after retries.
        LLMBadOutput
            If the response payload is missing expected ``choices[0].message.content``.
        """
        if not messages:
            raise ValueError("messages must be a non-empty list")

        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
        }
        if json_mode:
            body["response_format"] = {"type": "json_object"}

        payload = self._post_with_retry(body)
        self._log_usage(payload)

        try:
            choices = payload["choices"]
            content = choices[0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMBadOutput(
                f"Unexpected LLM response structure: {payload!r}"
            ) from exc

        if not isinstance(content, str):
            raise LLMBadOutput(
                f"Expected string content from LLM, got {type(content).__name__}"
            )

        return content

    def chat_json(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        """Request a JSON object from the LLM and parse it into a ``dict``.

        Strips accidental markdown ```` ```json ```` fences before parsing.

        Raises
        ------
        LLMBadOutput
            If the response cannot be parsed as JSON or is not a JSON object.
        """
        raw = self.chat(messages, json_mode=True)
        cleaned = raw.strip()
        fence_match = _CODE_FENCE_RE.match(cleaned)
        if fence_match:
            cleaned = fence_match.group(1).strip()

        try:
            parsed = json.loads(cleaned)
        except ValueError as exc:
            raise LLMBadOutput(f"Failed to parse LLM JSON output: {exc}") from exc

        if not isinstance(parsed, dict):
            raise LLMBadOutput(
                f"Expected JSON object from LLM, got {type(parsed).__name__}"
            )

        return parsed
