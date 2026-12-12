"""Evaluate the ambiguity classifier against the labeled 20-question set.

Reads ``LLM_BASE_URL``, ``LLM_API_KEY``, and ``LLM_MODEL`` from the environment
(no ``DATABASE_URL`` required). When ``LLM_BASE_URL`` is unset, the script skips
gracefully and exits with status 0 so CI and offline runs do not fail.

Usage:
    python eval/run_ambiguity.py
    python eval/run_ambiguity.py --dataset eval/ambiguity_set.json --delay 2.0
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ambiguity import AmbiguityResult, classify

DEFAULT_DATASET_PATH = Path(__file__).resolve().parent / "ambiguity_set.json"
AMBIGUOUS_ACCURACY_GATE = 0.90
FALSE_POSITIVE_RATE_GATE = 0.10


@dataclass(frozen=True)
class EvalMetrics:
    """Aggregated evaluation metrics for the ambiguity benchmark.

    Attributes:
        total: Total number of evaluated examples.
        correct: Number of examples whose predicted ``ambiguous`` flag matched.
        ambiguous_total: Number of ground-truth ambiguous examples.
        ambiguous_correct: Number of ambiguous examples classified as ambiguous.
        clear_total: Number of ground-truth clear examples.
        false_positives: Number of clear examples misclassified as ambiguous.
    """

    total: int
    correct: int
    ambiguous_total: int
    ambiguous_correct: int
    clear_total: int
    false_positives: int

    @property
    def overall_accuracy(self) -> float:
        """Fraction of all examples classified correctly."""
        return self.correct / self.total if self.total else 0.0

    @property
    def ambiguous_accuracy(self) -> float:
        """Recall on ground-truth ambiguous examples (PLAN.md target: >=0.90)."""
        return (
            self.ambiguous_correct / self.ambiguous_total
            if self.ambiguous_total
            else 1.0
        )

    @property
    def false_positive_rate(self) -> float:
        """Fraction of clear examples falsely flagged ambiguous (target: <0.10)."""
        return self.false_positives / self.clear_total if self.clear_total else 0.0

    @property
    def passed(self) -> bool:
        """Return ``True`` if both PLAN.md P4 acceptance gates are satisfied."""
        return (
            self.ambiguous_accuracy >= AMBIGUOUS_ACCURACY_GATE
            and self.false_positive_rate < FALSE_POSITIVE_RATE_GATE
        )


class OpenAICompatJsonClient:
    """Minimal OpenAI-compatible HTTP client implementing ``chat_json``.

    Used only by the standalone eval runner so it does not depend on ``app/llm.py``
    or a configured database.
    """

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        timeout_s: float = 30.0,
    ) -> None:
        """Initialize the OpenAI-compatible HTTP client.

        Args:
            base_url: Base URL of the OpenAI-compatible API (e.g. ``https://.../v1``).
            api_key: Bearer token for the API (may be empty for local servers).
            model: Model identifier to pass in ``chat/completions``.
            timeout_s: Request timeout in seconds.
        """
        self.endpoint = f"{base_url.rstrip('/')}/chat/completions"
        self.api_key = api_key
        self.model = model
        self.timeout_s = timeout_s

    def chat_json(self, messages: list[dict[str, str]]) -> str:
        """Call ``/chat/completions`` and return the assistant message content.

        Args:
            messages: Chat messages list.

        Returns:
            Raw assistant response text.

        Raises:
            httpx.HTTPError: On network or non-2xx HTTP responses.
        """
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.0,
        }
        with httpx.Client(timeout=self.timeout_s) as client:
            response = client.post(self.endpoint, headers=headers, json=payload)
            response.raise_for_status()
            body = response.json()
        return str(body["choices"][0]["message"]["content"])


def load_dataset(path: Path) -> list[dict[str, Any]]:
    """Load and validate the labeled ambiguity JSON dataset.

    Args:
        path: Path to ``ambiguity_set.json``.

    Returns:
        List of entry dicts containing ``question``, ``expected_ambiguous``,
        and ``reason``.

    Raises:
        TypeError: If an entry has an invalid field type.
        ValueError: If the JSON file is not a non-empty list.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"Expected non-empty JSON array in {path}")
    for idx, item in enumerate(raw):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("question"), str)
            or not isinstance(item.get("expected_ambiguous"), bool)
            or not isinstance(item.get("reason"), str)
        ):
            raise TypeError(f"Invalid dataset entry at index {idx} in {path}")
    return raw


def score_predictions(
    dataset: list[dict[str, Any]],
    results: list[AmbiguityResult],
) -> EvalMetrics:
    """Compute P4 accuracy and false-positive metrics from classifier outputs.

    Args:
        dataset: Ground-truth labeled dataset entries.
        results: Classifier ``AmbiguityResult`` outputs aligned with ``dataset``.

    Returns:
        Computed ``EvalMetrics``.

    Raises:
        ValueError: If ``dataset`` and ``results`` lengths differ.
    """
    if len(dataset) != len(results):
        raise ValueError("dataset and results must have equal length")

    correct = 0
    ambiguous_total = 0
    ambiguous_correct = 0
    clear_total = 0
    false_positives = 0

    for item, result in zip(dataset, results, strict=True):
        expected = item["expected_ambiguous"]
        predicted = result.ambiguous
        if predicted == expected:
            correct += 1
        if expected:
            ambiguous_total += 1
            if predicted:
                ambiguous_correct += 1
        else:
            clear_total += 1
            if predicted:
                false_positives += 1

    return EvalMetrics(
        total=len(dataset),
        correct=correct,
        ambiguous_total=ambiguous_total,
        ambiguous_correct=ambiguous_correct,
        clear_total=clear_total,
        false_positives=false_positives,
    )


def main(argv: list[str] | None = None) -> int:
    """Run the ambiguity evaluation CLI.

    Args:
        argv: Optional CLI argument list (defaults to ``sys.argv[1:]``).

    Returns:
        Exit code: ``0`` on pass or graceful skip when ``LLM_BASE_URL`` is unset;
        ``1`` if evaluation gates fail.
    """
    parser = argparse.ArgumentParser(
        description="Evaluate ambiguity classifier on labeled dataset."
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Path to labeled JSON dataset (default: eval/ambiguity_set.json).",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.0,
        help="Optional delay in seconds between LLM calls (rate-limit spacing).",
    )
    args = parser.parse_args(argv)

    base_url = os.getenv("LLM_BASE_URL", "").strip()
    api_key = os.getenv("LLM_API_KEY", "").strip()
    model = os.getenv("LLM_MODEL", "").strip()

    if not base_url:
        print("SKIP: LLM_BASE_URL is not set; skipping live ambiguity evaluation.")
        return 0
    if not model:
        print("SKIP: LLM_MODEL is not set; skipping live ambiguity evaluation.")
        return 0

    dataset = load_dataset(args.dataset)
    client = OpenAICompatJsonClient(base_url=base_url, api_key=api_key, model=model)

    results: list[AmbiguityResult] = []
    for idx, item in enumerate(dataset):
        if idx > 0 and args.delay > 0:
            time.sleep(args.delay)
        result = classify(item["question"], llm=client)
        results.append(result)
        status = "OK" if result.ambiguous == item["expected_ambiguous"] else "MISS"
        print(
            f"[{status}] expected={item['expected_ambiguous']} "
            f"got={result.ambiguous} | {item['question']}"
        )

    metrics = score_predictions(dataset, results)
    print("\n--- Ambiguity Eval Summary ---")
    print(f"Overall accuracy   : {metrics.correct}/{metrics.total} ({metrics.overall_accuracy:.1%})")
    print(
        f"Ambiguous recall   : {metrics.ambiguous_correct}/{metrics.ambiguous_total} "
        f"({metrics.ambiguous_accuracy:.1%}, gate >= {AMBIGUOUS_ACCURACY_GATE:.0%})"
    )
    print(
        f"Clear false-pos    : {metrics.false_positives}/{metrics.clear_total} "
        f"({metrics.false_positive_rate:.1%}, gate < {FALSE_POSITIVE_RATE_GATE:.0%})"
    )
    print(f"Result             : {'PASS' if metrics.passed else 'FAIL'}")
    return 0 if metrics.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
