"""FrontierDSH's usage parsing and overlay (harness_adapters/dsh.py)."""

from __future__ import annotations

import json
from pathlib import Path

from harness_adapters.dsh import DISABLED_ENTRIES, dsh_stdout_usage, dsh_usage


def _write_session(root: Path, events: list[dict]) -> None:
    path = root / "--app--" / "session-fixture" / "session.v4.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")


def _usage(i: int, o: int, cr: int = 0, cw: int = 0) -> dict:
    return {"inputTokens": i, "outputTokens": o, "cacheReadTokens": cr, "cacheWriteTokens": cw}


def test_session_usage_sums_messages_summaries_and_failed_attempts(tmp_path: Path) -> None:
    _write_session(tmp_path, [
        {"type": "session", "version": 4},
        {"type": "assistant/message", "seq": 1, "data": {"usage": _usage(100, 10, 900)}},
        {"type": "assistant/message", "seq": 2, "data": {"usage": _usage(5, 20, 1000, 7)}},
        {"type": "compaction/summary", "seq": 3, "data": {"usage": _usage(50, 30)}},
        {"type": "assistant/attempt", "seq": 4, "data": {"stream": [
            {"type": "chunk", "chunk": {"type": "usage", "usage": _usage(1, 2, 3)}}]}},
        {"type": "tool/result", "seq": 5, "data": {"usage": _usage(999, 999)}},
    ])
    usage = dsh_usage(tmp_path)
    assert usage["n_requests"] == 4
    assert usage["n_input_tokens"] == (100 + 900) + (5 + 1000 + 7) + 50 + (1 + 3)
    assert usage["n_cache_read_tokens"] == 900 + 1000 + 3
    assert usage["n_cache_write_tokens"] == 7
    assert usage["n_output_tokens"] == 10 + 20 + 30 + 2
    assert usage["warnings"] == []


def test_a_compressed_log_left_behind_is_reported(tmp_path: Path) -> None:
    path = tmp_path / "--app--" / "s" / "session.v4.jsonl.zstd"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"fixture")
    usage = dsh_usage(tmp_path)
    assert usage["n_requests"] is None
    assert any("left compressed" in w for w in usage["warnings"])


def test_stdout_fallback_sums_step_end_usage() -> None:
    events = [
        {"type": "status", "phase": "step_start"},
        {"type": "status", "phase": "step_end", "usage": _usage(10, 1, 90)},
        {"type": "status", "phase": "step_end"},
        {"type": "status", "phase": "step_end", "usage": _usage(20, 2, 80)},
    ]
    usage = dsh_stdout_usage(events)
    assert (usage["n_requests"], usage["n_input_tokens"], usage["n_output_tokens"]) == (2, 200, 3)


def test_overlay_disables_web_and_the_unrecorded_title_call() -> None:
    assert "tool-web" in DISABLED_ENTRIES
    assert "session-title-llm" in DISABLED_ENTRIES
