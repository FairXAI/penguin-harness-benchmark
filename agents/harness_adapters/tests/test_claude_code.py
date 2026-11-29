"""FrontierClaudeCode's usage parsing (harness_adapters/claude_code.py)."""

from __future__ import annotations

from harness_adapters.claude_code import claude_usage

MODEL = "fixture-model"


def _assistant(mid: str, i: int, cr: int, o: int) -> dict:
    return {"type": "assistant", "message": {"id": mid, "content": [], "usage": {
        "input_tokens": i, "cache_read_input_tokens": cr, "cache_creation_input_tokens": 0,
        "output_tokens": o}}}


def test_result_event_model_usage_wins() -> None:
    events = [
        _assistant("m1", 10, 90, 0),
        {"type": "result", "total_cost_usd": 3.0, "modelUsage": {MODEL: {
            "inputTokens": 10, "cacheReadInputTokens": 90, "cacheCreationInputTokens": 5,
            "outputTokens": 40, "costUSD": 2.5}}},
    ]
    usage = claude_usage(events, MODEL, [_assistant("m1", 1, 1, 1)])
    assert (usage["n_input_tokens"], usage["n_cache_read_tokens"], usage["n_output_tokens"]) == (105, 90, 40)
    assert usage["n_requests"] == 1
    assert usage["harness_reported_cost_usd"] == 2.5


def test_stopped_run_reads_the_transcripts_not_the_stream_zeros() -> None:
    # The stream repeats each message per content block with output_tokens 0 (2.1.332, T65 A4).
    stream = [_assistant("m1", 100, 0, 0), _assistant("m1", 100, 0, 0), _assistant("m2", 20, 100, 0)]
    transcripts = [_assistant("m1", 100, 0, 86), _assistant("m1", 100, 0, 86),
                   _assistant("m2", 20, 100, 1600)]
    usage = claude_usage(stream, MODEL, transcripts)
    assert usage["n_output_tokens"] == 86 + 1600
    assert usage["n_input_tokens"] == 100 + 20 + 100
    assert usage["n_cache_read_tokens"] == 100
    assert usage["n_requests"] == 2
    assert any("session transcripts" in w for w in usage["warnings"])


def test_stopped_run_without_transcripts_leaves_output_unknown() -> None:
    usage = claude_usage([_assistant("m1", 100, 0, 0)], MODEL, [])
    assert usage["n_output_tokens"] is None
    assert usage["n_input_tokens"] == 100
    assert any("n_output unknown" in w for w in usage["warnings"])
