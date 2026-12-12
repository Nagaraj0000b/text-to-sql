"""Ambiguity classification gate and clarification round tracking.

This module implements Phase P4 of the text-to-sql pipeline:
- Classifying whether a user question is clear enough for SQL generation or
  contains a blocking ambiguity that requires clarification.
- Enforcing the PLAN.md default bias toward "clear" (unparseable or malformed
  classifier outputs fall back to clear so the user is never blocked).
- Tracking per-session clarification rounds with a hard cap (default: 2 rounds),
  after which the pipeline proceeds with explicit stated assumptions.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
AMBIGUITY_PROMPT_PATH = PROMPTS_DIR / "ambiguity.md"
FEWSHOT_PROMPT_PATH = PROMPTS_DIR / "fewshot_ambiguity.md"

_CODE_FENCE_RE = re.compile(
    r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$",
    re.DOTALL | re.IGNORECASE,
)

_ALLOWED_HISTORY_ROLES = frozenset({"user", "assistant", "system"})


@runtime_checkable
class LLMJsonClient(Protocol):
    """Protocol for an injected LLM client supporting JSON chat completions.

    Matches the ``LLMClient.chat_json`` interface without hard-importing
    ``app.llm`` so tests and callers can inject fakes or alternative adapters.
    """

    def chat_json(self, messages: list[dict[str, str]]) -> Any:
        """Send chat messages and return a JSON string or parsed JSON mapping.

        Args:
            messages: Ordered list of OpenAI-style message dicts
                (``{"role": ..., "content": ...}``).

        Returns:
            Either a raw JSON string (possibly wrapped in markdown fences) or
            an already-parsed ``dict`` matching the classifier schema.
        """
        ...


@dataclass(frozen=True)
class AmbiguityResult:
    """Structured result from the ambiguity classifier.

    Attributes:
        ambiguous: ``True`` if a blocking ambiguity was detected and a
            clarification question should be considered; ``False`` otherwise.
        reason: Brief explanation of why the question is clear or what
            blocking dimension is missing.
        clarification: Single clarifying question to show the user when
            ``ambiguous`` is ``True``; always ``None`` when ``ambiguous`` is
            ``False``.
    """

    ambiguous: bool
    reason: str
    clarification: str | None = None


@lru_cache(maxsize=1)
def load_ambiguity_system_prompt() -> str:
    """Load and combine the ambiguity classifier prompt and few-shot examples.

    Returns:
        Combined system prompt string ready for the LLM ``system`` message.

    Raises:
        FileNotFoundError: If either prompt template file is missing.
    """
    base_prompt = AMBIGUITY_PROMPT_PATH.read_text(encoding="utf-8").strip()
    fewshot_prompt = FEWSHOT_PROMPT_PATH.read_text(encoding="utf-8").strip()
    return f"{base_prompt}\n\n{fewshot_prompt}"


def _sanitize_history(
    history: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, str]]:
    """Validate and normalize conversation history turns for classifier context.

    Only retains entries with an allowed role and non-empty string content so
    malformed or untrusted session records cannot corrupt the LLM payload.

    Args:
        history: Optional sequence of prior message mappings.

    Returns:
        List of clean ``{"role": str, "content": str}`` dictionaries.
    """
    if not history:
        return []
    cleaned: list[dict[str, str]] = []
    for turn in history:
        if not isinstance(turn, Mapping):
            continue
        role = turn.get("role")
        content = turn.get("content")
        if (
            isinstance(role, str)
            and role in _ALLOWED_HISTORY_ROLES
            and isinstance(content, str)
            and content.strip()
        ):
            cleaned.append({"role": role, "content": content.strip()})
    return cleaned


def _build_messages(
    question: str,
    history: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Assemble the chat messages payload for the ambiguity classifier.

    Args:
        question: The current user question (already validated non-empty).
        history: Optional prior conversation turns for follow-up context.

    Returns:
        Ordered list of chat message dicts starting with the system prompt,
        followed by sanitized history (if any) and the current user question.
    """
    messages: list[dict[str, str]] = [
        {"role": "system", "content": load_ambiguity_system_prompt()}
    ]
    messages.extend(_sanitize_history(history))
    messages.append({"role": "user", "content": question})
    return messages


def _strip_code_fences(raw: str) -> str:
    """Remove surrounding markdown code fences from a raw text response.

    Args:
        raw: Raw string returned by an LLM.

    Returns:
        Inner text with leading/trailing whitespace and code fences removed.
    """
    text = raw.strip()
    match = _CODE_FENCE_RE.match(text)
    if match:
        return match.group(1).strip()
    return text


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """Parse a JSON object from raw LLM text, tolerating fences or wrapper text.

    Strategy:
    1. Strip markdown fences and attempt direct ``json.loads``.
    2. If that fails, locate the outermost ``{...}`` substring and parse it.
    3. Only accept JSON objects (``dict``); reject arrays, scalars, or errors.

    Args:
        text: Raw classifier output text.

    Returns:
        Parsed dictionary if valid JSON object is found, otherwise ``None``.
    """
    cleaned = _strip_code_fences(text)
    if not cleaned:
        return None

    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
        return None
    except json.JSONDecodeError:
        pass

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(cleaned[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _clear_fallback(reason: str) -> AmbiguityResult:
    """Construct a safe default-clear ``AmbiguityResult``.

    Args:
        reason: Diagnostic explanation for why the fallback was triggered.

    Returns:
        An ``AmbiguityResult`` with ``ambiguous=False`` and ``clarification=None``.
    """
    return AmbiguityResult(ambiguous=False, reason=reason, clarification=None)


def parse_ambiguity_response(raw: Any) -> AmbiguityResult:
    """Parse and validate a raw LLM response into an ``AmbiguityResult``.

    Enforces the PLAN.md default-bias rule: any unparseable, malformed, or
    schema-invalid response falls back to ``ambiguous=False`` rather than
    blocking the pipeline or raising an unhandled error.

    Args:
        raw: Raw return value from ``llm.chat_json`` (``str`` or ``dict``).

    Returns:
        Validated ``AmbiguityResult``.
    """
    data: dict[str, Any] | None
    if isinstance(raw, Mapping):
        data = dict(raw)
    elif isinstance(raw, str):
        data = _extract_json_object(raw)
    else:
        return _clear_fallback("Fallback to clear: unsupported response type.")

    if data is None:
        return _clear_fallback("Fallback to clear: unparseable JSON response.")

    ambiguous = data.get("ambiguous")
    if not isinstance(ambiguous, bool):
        return _clear_fallback("Fallback to clear: missing or non-boolean 'ambiguous' field.")

    raw_reason = data.get("reason")
    reason = raw_reason.strip() if isinstance(raw_reason, str) else ""

    if not ambiguous:
        return AmbiguityResult(
            ambiguous=False,
            reason=reason or "Question is clear.",
            clarification=None,
        )

    # Prefer the prompt contract key 'question'; accept 'clarification' as fallback.
    raw_question = data.get("question")
    if raw_question is None and "clarification" in data:
        raw_question = data.get("clarification")

    if not isinstance(raw_question, str) or not raw_question.strip():
        return _clear_fallback(
            "Fallback to clear: ambiguous flagged without a clarifying question."
        )

    return AmbiguityResult(
        ambiguous=True,
        reason=reason or "Blocking ambiguity detected.",
        clarification=raw_question.strip(),
    )


def classify(
    question: str,
    history: Sequence[Mapping[str, Any]] | None = None,
    llm: LLMJsonClient | None = None,
) -> AmbiguityResult:
    """Classify whether a user question requires clarification before SQL generation.

    Args:
        question: Plain-English data question from the user.
        history: Optional prior chat turns so follow-up questions inherit context.
        llm: Injected LLM client implementing ``chat_json(messages)``.

    Returns:
        ``AmbiguityResult`` with ``ambiguous``, ``reason``, and optional
        ``clarification`` text.

    Raises:
        ValueError: If ``question`` is not a non-empty string or ``llm`` is ``None``.
    """
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question must be a non-empty string")
    if llm is None:
        raise ValueError("llm client must be provided")

    messages = _build_messages(question.strip(), history=history)
    raw_response = llm.chat_json(messages)
    return parse_ambiguity_response(raw_response)


def assumptions_note(result: AmbiguityResult) -> str:
    """Build a user-facing stated-assumptions note when clarification rounds end.

    Called after the clarification round cap is reached so the pipeline can
    proceed with SQL generation while transparently communicating what was
    assumed.

    Args:
        result: The ``AmbiguityResult`` from the classifier.

    Returns:
        Human-readable note explaining that best-guess assumptions are being
        used and summarizing the unresolved ambiguity.
    """
    detail = result.reason.strip() if result.reason else "unspecified scope or metric"
    return (
        "Proceeding with best-guess assumptions after reaching the clarification "
        f"limit. Ambiguity noted: {detail}"
    )


class ClarificationRoundTracker:
    """Per-session tracker enforcing the maximum clarification round limit.

    Tracks how many clarification prompts have been emitted for each session
    and decides whether another clarification should be asked or whether the
    pipeline should proceed with stated assumptions.

    Attributes:
        max_rounds: Maximum number of clarification rounds allowed per question
            or session flow (defaults to ``2`` per PLAN.md).
    """

    def __init__(self, max_rounds: int = 2) -> None:
        """Initialize the tracker.

        Args:
            max_rounds: Maximum clarification rounds before proceeding with
                assumptions. Must be a non-negative integer.

        Raises:
            ValueError: If ``max_rounds`` is negative.
        """
        if max_rounds < 0:
            raise ValueError("max_rounds must be >= 0")
        self.max_rounds = max_rounds
        self._counts: dict[str, int] = {}

    def should_ask(self, rounds_so_far: int) -> bool:
        """Return whether another clarification question may be asked.

        Args:
            rounds_so_far: Number of clarification rounds already asked.

        Returns:
            ``True`` if ``rounds_so_far < self.max_rounds``, else ``False``.

        Raises:
            ValueError: If ``rounds_so_far`` is negative.
        """
        if rounds_so_far < 0:
            raise ValueError("rounds_so_far must be >= 0")
        return rounds_so_far < self.max_rounds

    def rounds(self, session_id: str) -> int:
        """Return the number of clarification rounds recorded for a session.

        Args:
            session_id: Unique session identifier.

        Returns:
            Integer count of clarification rounds recorded so far (0 if unseen).
        """
        return self._counts.get(session_id, 0)

    def should_ask_session(self, session_id: str) -> bool:
        """Check whether a specific session can ask another clarification.

        Args:
            session_id: Unique session identifier.

        Returns:
            ``True`` if the session has asked fewer than ``max_rounds`` times.
        """
        return self.should_ask(self.rounds(session_id))

    def record_round(self, session_id: str) -> int:
        """Increment and return the clarification round count for a session.

        Args:
            session_id: Unique session identifier.

        Returns:
            Updated round count after incrementing by 1.
        """
        new_count = self._counts.get(session_id, 0) + 1
        self._counts[session_id] = new_count
        return new_count

    def reset(self, session_id: str) -> None:
        """Reset the clarification round counter for a session.

        Typically called once a question resolves to SQL generation so a later
        question in the same chat session starts fresh at round 0.

        Args:
            session_id: Unique session identifier.
        """
        self._counts.pop(session_id, None)

    @staticmethod
    def assumptions_note(result: AmbiguityResult) -> str:
        """Return the stated-assumptions text for an unresolved ambiguity.

        Args:
            result: The classifier ``AmbiguityResult``.

        Returns:
            Stated-assumptions string from module-level :func:`assumptions_note`.
        """
        return assumptions_note(result)
