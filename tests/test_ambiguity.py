"""P4 test gate: ambiguity classifier, round tracker, false-positive gate, eval set."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.ambiguity import (
    AmbiguityResult,
    ClarificationRoundTracker,
    LLMJsonClient,
    assumptions_note,
    classify,
    load_ambiguity_system_prompt,
    parse_ambiguity_response,
)
from eval.run_ambiguity import (
    DEFAULT_DATASET_PATH,
    load_dataset,
    score_predictions,
)
from eval.run_ambiguity import main as run_eval_main

ROOT = Path(__file__).resolve().parent.parent


class CannedLLM:
    """Fake LLM implementing ``LLMJsonClient`` with canned responses."""

    def __init__(self, responses: dict[str, Any] | Any) -> None:
        """Initialize with either a question->response map or a fixed response."""
        self._responses = responses
        self.calls: list[list[dict[str, str]]] = []

    def chat_json(self, messages: list[dict[str, str]]) -> Any:
        """Record messages and return the matching canned response."""
        self.calls.append(messages)
        if isinstance(self._responses, dict) and not (
            "ambiguous" in self._responses and "reason" in self._responses
        ):
            question = messages[-1]["content"]
            return self._responses[question]
        return self._responses


# The 10 labeled examples from app/prompts/fewshot_ambiguity.md
CLEAR_FIVE: list[tuple[str, str]] = [
    (
        "total revenue by vendor in January 2024",
        "Metric (total revenue), grouping (vendor), and period (January 2024) are clear.",
    ),
    (
        "how many yellow taxi trips happened in Q1 2024?",
        "Metric (trip count), taxi type (yellow), and period (Q1 2024) are clear.",
    ),
    (
        "top 10 pickup zones by trip count in February 2024",
        "Entity (pickup zones), metric (trip count), limit (10), and period are clear.",
    ),
    (
        "average trip distance and fare amount by payment type in March 2024",
        "Metrics, grouping (payment type), and period (March 2024) are clear.",
    ),
    (
        "daily total fare for trips starting in Manhattan in January 2024",
        "Metric (total fare), daily bucket, Manhattan pickup filter, and period are clear.",
    ),
]

AMBIGUOUS_FIVE: list[tuple[str, str, str]] = [
    (
        "show me the top drivers",
        "No driver column exists, 'top' metric is undefined, and no time range is given.",
        "Did you mean top vendors or pickup zones, ranked by which metric, and for what period?",
    ),
    (
        "how did we do last month?",
        "Undefined metric ('how did we do') and unanchored relative time ('last month').",
        "Which metric (trips, revenue, average fare) and which specific month should I query?",
    ),
    (
        "compare the best areas",
        "Undefined metric for 'best', unclear pickup vs dropoff zone/borough, no time range.",
        "Should I compare pickup or dropoff zones by revenue or trip count, and for what period?",
    ),
    (
        "what is the average?",
        "Missing target metric (fare, total amount, distance, passengers) and time period.",
        "Average of which metric (fare, total amount, distance, or passengers) and for what period?",
    ),
    (
        "show me the busy ones",
        "Unclear entity ('ones'), undefined threshold for 'busy', and no time range.",
        "Which entity (pickup zones, boroughs, or hours) by trip count or revenue, and for what period?",
    ),
]


# --- JSON parsing & fallback ---


def test_parse_clean_json_clear():
    raw = json.dumps(
        {"ambiguous": False, "reason": "All dimensions specified.", "question": None}
    )
    result = parse_ambiguity_response(raw)
    assert result == AmbiguityResult(
        ambiguous=False,
        reason="All dimensions specified.",
        clarification=None,
    )


def test_parse_clean_json_ambiguous():
    raw = json.dumps(
        {
            "ambiguous": True,
            "reason": "Missing metric and date range.",
            "question": "Which metric and time range do you want?",
        }
    )
    result = parse_ambiguity_response(raw)
    assert result == AmbiguityResult(
        ambiguous=True,
        reason="Missing metric and date range.",
        clarification="Which metric and time range do you want?",
    )


@pytest.mark.parametrize(
    "raw",
    [
        '```json\n{"ambiguous": true, "reason": "No metric", "question": "Which metric?"}\n```',
        '```\n{"ambiguous": true, "reason": "No metric", "question": "Which metric?"}\n```',
        'Here is the JSON:\n{"ambiguous": true, "reason": "No metric", "question": "Which metric?"}\nThanks!',
    ],
)
def test_parse_fenced_and_wrapped_json(raw: str):
    result = parse_ambiguity_response(raw)
    assert result.ambiguous is True
    assert result.reason == "No metric"
    assert result.clarification == "Which metric?"


def test_parse_dict_response_supported():
    raw = {"ambiguous": False, "reason": "Clear query.", "question": "ignored"}
    result = parse_ambiguity_response(raw)
    assert result.ambiguous is False
    assert result.clarification is None


@pytest.mark.parametrize(
    "garbage",
    [
        "",
        "   ",
        "not json at all",
        "{broken json",
        '["not", "an", "object"]',
        '{"reason": "missing ambiguous bool", "question": null}',
        '{"ambiguous": "yes", "reason": "wrong type", "question": "huh?"}',
        '{"ambiguous": true, "reason": "no question provided", "question": null}',
        '{"ambiguous": true, "reason": "blank question", "question": "   "}',
        12345,
        None,
    ],
)
def test_parse_garbage_falls_back_to_clear(garbage: Any):
    result = parse_ambiguity_response(garbage)
    assert result.ambiguous is False
    assert result.clarification is None
    assert "Fallback to clear" in result.reason


# --- Classifier logic on 10 labeled examples ---


def _build_ten_example_canned_map() -> dict[str, str]:
    canned: dict[str, str] = {}
    for question, reason in CLEAR_FIVE:
        canned[question] = json.dumps(
            {"ambiguous": False, "reason": reason, "question": None}
        )
    for question, reason, clarification in AMBIGUOUS_FIVE:
        canned[question] = json.dumps(
            {"ambiguous": True, "reason": reason, "question": clarification}
        )
    return canned


@pytest.mark.parametrize(
    ("question", "expected_ambiguous"),
    [(q, False) for q, _ in CLEAR_FIVE] + [(q, True) for q, _, _ in AMBIGUOUS_FIVE],
)
def test_classify_ten_labeled_examples(question: str, expected_ambiguous: bool):
    llm = CannedLLM(_build_ten_example_canned_map())
    assert isinstance(llm, LLMJsonClient)

    result = classify(question, llm=llm)
    assert result.ambiguous is expected_ambiguous
    assert result.reason
    if expected_ambiguous:
        assert result.clarification is not None and len(result.clarification) > 0
    else:
        assert result.clarification is None


def test_classify_embeds_prompts_and_history():
    llm = CannedLLM(
        json.dumps({"ambiguous": False, "reason": "Resolved via history.", "question": None})
    )
    history = [
        {"role": "user", "content": "show me revenue"},
        {"role": "assistant", "content": "For which time range?"},
        {"role": "invalid_role", "content": "should be stripped"},
    ]

    result = classify("January 2024", history=history, llm=llm)
    assert result.ambiguous is False
    assert len(llm.calls) == 1

    sent_messages = llm.calls[0]
    assert sent_messages[0]["role"] == "system"
    # System prompt must embed both base prompt and few-shot examples
    assert "Default bias is CLEAR" in sent_messages[0]["content"]
    assert "total revenue by vendor in January 2024" in sent_messages[0]["content"]
    assert "show me the top drivers" in sent_messages[0]["content"]
    # Sanitized history preserved, invalid role excluded
    assert sent_messages[1] == {"role": "user", "content": "show me revenue"}
    assert sent_messages[2] == {"role": "assistant", "content": "For which time range?"}
    assert sent_messages[3] == {"role": "user", "content": "January 2024"}


def test_classify_input_validation():
    llm = CannedLLM('{"ambiguous": false, "reason": "ok", "question": null}')
    with pytest.raises(ValueError, match="non-empty"):
        classify("   ", llm=llm)
    with pytest.raises(ValueError, match="llm client"):
        classify("total revenue in January 2024", llm=None)


def test_prompt_files_load_cleanly():
    prompt = load_ambiguity_system_prompt()
    assert "ambiguous" in prompt
    assert "show me the top drivers" in prompt
    assert "total revenue by vendor in January 2024" in prompt


# --- ClarificationRoundTracker & E2E flow ---


def test_round_tracker_should_ask_bounds():
    tracker = ClarificationRoundTracker(max_rounds=2)
    assert tracker.should_ask(0) is True
    assert tracker.should_ask(1) is True
    assert tracker.should_ask(2) is False
    assert tracker.should_ask(3) is False

    with pytest.raises(ValueError):
        tracker.should_ask(-1)
    with pytest.raises(ValueError):
        ClarificationRoundTracker(max_rounds=-1)


def test_round_tracker_per_session_and_assumptions_note():
    tracker = ClarificationRoundTracker(max_rounds=2)
    assert tracker.rounds("sess-a") == 0
    assert tracker.should_ask_session("sess-a") is True

    assert tracker.record_round("sess-a") == 1
    assert tracker.should_ask_session("sess-a") is True
    assert tracker.rounds("sess-b") == 0

    assert tracker.record_round("sess-a") == 2
    assert tracker.should_ask_session("sess-a") is False

    result = AmbiguityResult(
        ambiguous=True,
        reason="Missing time range.",
        clarification="Which month should I query?",
    )
    note = assumptions_note(result)
    assert "assumptions" in note.lower()
    assert "Missing time range." in note
    assert tracker.assumptions_note(result) == note

    tracker.reset("sess-a")
    assert tracker.rounds("sess-a") == 0
    assert tracker.should_ask_session("sess-a") is True


def test_e2e_clarification_loop_caps_at_two_rounds():
    """Verify full E2E flow: ask at rounds 0 & 1, proceed with assumptions at round 2."""
    tracker = ClarificationRoundTracker(max_rounds=2)
    session_id = "session-e2e"
    llm = CannedLLM(
        json.dumps(
            {
                "ambiguous": True,
                "reason": "Metric and time range still unclear.",
                "question": "Could you specify the metric and date range?",
            }
        )
    )

    actions: list[tuple[str, str]] = []
    history: list[dict[str, str]] = []

    for turn_text in ("show me the best", "just the good ones", "whatever you think"):
        res = classify(turn_text, history=history, llm=llm)
        if res.ambiguous and tracker.should_ask(tracker.rounds(session_id)):
            tracker.record_round(session_id)
            assert res.clarification is not None
            actions.append(("ask", res.clarification))
            history.append({"role": "user", "content": turn_text})
            history.append({"role": "assistant", "content": res.clarification})
        else:
            note = assumptions_note(res) if res.ambiguous else ""
            actions.append(("proceed", note))
            tracker.reset(session_id)

    assert [kind for kind, _ in actions] == ["ask", "ask", "proceed"]
    assert "Metric and time range still unclear." in actions[2][1]
    assert tracker.rounds(session_id) == 0


# --- False-positive gate (<10% on clear questions) ---


def test_false_positive_gate_zero_clarifications_on_clear_questions():
    """PLAN.md gate: clear questions must trigger ZERO clarification prompts (<10% FP)."""
    canned = _build_ten_example_canned_map()
    llm = CannedLLM(canned)
    tracker = ClarificationRoundTracker(max_rounds=2)

    clarifications_emitted = 0
    for question, _ in CLEAR_FIVE:
        result = classify(question, llm=llm)
        if result.ambiguous and tracker.should_ask(0):
            clarifications_emitted += 1
        assert result.clarification is None

    false_positive_rate = clarifications_emitted / len(CLEAR_FIVE)
    assert clarifications_emitted == 0
    assert false_positive_rate < 0.10


# --- Eval set & runner ---


def test_eval_ambiguity_set_schema_and_balance():
    dataset = load_dataset(DEFAULT_DATASET_PATH)
    assert len(dataset) == 20
    clear_items = [d for d in dataset if d["expected_ambiguous"] is False]
    ambiguous_items = [d for d in dataset if d["expected_ambiguous"] is True]
    assert len(clear_items) == 10
    assert len(ambiguous_items) == 10


def test_eval_score_predictions_and_skip_without_env(monkeypatch, capsys):
    dataset = load_dataset(DEFAULT_DATASET_PATH)
    perfect_preds = [
        AmbiguityResult(
            ambiguous=item["expected_ambiguous"],
            reason=item["reason"],
            clarification="Clarify?" if item["expected_ambiguous"] else None,
        )
        for item in dataset
    ]
    metrics = score_predictions(dataset, perfect_preds)
    assert metrics.overall_accuracy == 1.0
    assert metrics.ambiguous_accuracy == 1.0
    assert metrics.false_positive_rate == 0.0
    assert metrics.passed is True

    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    exit_code = run_eval_main([])
    captured = capsys.readouterr()
    assert exit_code == 0
    assert "SKIP" in captured.out
