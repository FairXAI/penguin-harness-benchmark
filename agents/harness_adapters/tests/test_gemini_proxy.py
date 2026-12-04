"""The gemini protocol proxy (harness_adapters/common/gemini_proxy.py).

The replies in fixtures/gemini_proxy_fixture/ are real gemini-4-hydrogen replies from the
gateway's Google interface (evidence D-22-gemini-proxy/record_fixtures.sh, 2026-11-30); the
HTTP tests serve them from a local fake upstream.
"""

from __future__ import annotations

import http.server
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from harness_adapters.common import gemini_proxy as gp

FIXTURES = Path(__file__).parent / "fixtures" / "gemini_proxy_fixture"
FIXTURE_KEY = "fixture-gemini-key-0123456789abcdef"
SCHEMA = {"type": "object", "properties": {"command": {"type": "string"}}, "required": ["command"],
          "additionalProperties": False, "$schema": "http://json-schema.org/draft-07/schema#"}


def _settings(**extra: Any) -> gp.Settings:
    values = {"upstream_base": "http://fixture.invalid/api/google", "model": "fixture-gemini",
              "thinking_level": "max", "max_output_tokens": 65536, **extra}
    return gp.Settings(**values)


def _fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _chunks(name: str) -> list[dict]:
    return [json.loads(d) for d in gp.iter_sse(_fixture(name).splitlines(keepends=True))]


# -- Anthropic request -> Gemini ------------------------------------------------------------


def _anthropic_body(**extra: Any) -> dict:
    return {
        "model": "claude-sonnet-alias", "max_tokens": 32000, "stream": True,
        "thinking": {"type": "enabled", "budget_tokens": 31999},
        "system": [{"type": "text", "text": "You are Claude Code."},
                   {"type": "text", "text": "Env: /app", "cache_control": {"type": "ephemeral"}}],
        "tools": [{"name": "Bash", "description": "Run a command", "input_schema": SCHEMA},
                  {"type": "web_search_20250305", "name": "web_search"}],
        "messages": [
            {"role": "user", "content": "Run echo a and echo b."},
            {"role": "assistant", "content": [
                {"type": "thinking", "thinking": "x", "signature": "y"},
                {"type": "text", "text": "Running both."},
                {"type": "tool_use", "id": "call_1", "name": "Bash", "input": {"command": "echo a"}},
                {"type": "tool_use", "id": "call_2", "name": "Bash", "input": {"command": "echo b"}}]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call_1", "content": "a\n"},
                {"type": "tool_result", "tool_use_id": "call_2", "is_error": True,
                 "content": [{"type": "text", "text": "b failed"}]},
                {"type": "text", "text": "<system-reminder>keep going</system-reminder>"}]},
        ],
        **extra,
    }


@pytest.mark.parametrize("level", ["high", "max"])
def test_anthropic_request_passes_content_and_sets_the_launch_settings(level) -> None:
    cache = gp.SignatureCache()
    cache.put("fc:call_1", "sig-1")
    body, notes = gp.anthropic_request(_anthropic_body(), _settings(thinking_level=level), cache)
    assert body["systemInstruction"] == {"parts": [{"text": "You are Claude Code."}, {"text": "Env: /app"}]}
    assert body["tools"] == [{"functionDeclarations": [
        {"name": "Bash", "description": "Run a command", "parametersJsonSchema": SCHEMA}]}]
    assert notes["dropped"] == ["tool:web_search_20250305"]
    # the launch settings, not the client's thinking budget; the smaller client cap wins
    assert body["generationConfig"] == {"maxOutputTokens": 32000, "thinkingConfig": {"thinkingLevel": level}}
    turns = body["contents"]
    assert [t["role"] for t in turns] == ["user", "model", "user", "user"]
    model = turns[1]["parts"]
    assert model[0] == {"text": "Running both."}
    assert model[1] == {"functionCall": {"name": "Bash", "args": {"command": "echo a"}, "id": "call_1"},
                        "thoughtSignature": "sig-1"}
    assert "thoughtSignature" not in model[2]  # only the first call of a step carries one
    assert turns[2]["parts"] == [
        {"functionResponse": {"name": "Bash", "id": "call_1", "response": {"output": "a\n"}}},
        {"functionResponse": {"name": "Bash", "id": "call_2", "response": {"error": "b failed"}}}]
    # text after the tool results goes in a user turn of its own (Gemini 400s otherwise)
    assert turns[3]["parts"] == [{"text": "<system-reminder>keep going</system-reminder>"}]
    assert notes["placeholder_signatures"] == 0


def test_anthropic_request_uses_a_placeholder_for_an_unknown_signature_and_the_cap() -> None:
    body, notes = gp.anthropic_request(_anthropic_body(max_tokens=10**9), _settings(), gp.SignatureCache())
    first_call = body["contents"][1]["parts"][1]
    assert first_call["thoughtSignature"] == gp.PLACEHOLDER_SIGNATURE
    assert "thoughtSignature" not in body["contents"][1]["parts"][2]
    assert notes["placeholder_signatures"] == 1
    assert body["generationConfig"]["maxOutputTokens"] == 65536


def test_anthropic_tool_choice_and_text_before_a_result_stays_in_the_turn() -> None:
    message = {"role": "user", "content": [{"type": "text", "text": "note"},
                                           {"type": "tool_result", "tool_use_id": "x", "content": "ok"}]}
    body = {"max_tokens": 100, "messages": [message], "tools": [{"name": "t", "input_schema": SCHEMA}],
            "tool_choice": {"type": "tool", "name": "t"}}
    gemini, _ = gp.anthropic_request(body, _settings(), gp.SignatureCache())
    assert gemini["toolConfig"] == {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["t"]}}
    assert len(gemini["contents"]) == 1
    assert [list(p) for p in gemini["contents"][0]["parts"]] == [["text"], ["functionResponse"]]


def test_generated_ids_are_not_sent_upstream() -> None:
    cid = gp.GENERATED_ID_PREFIX + "abc"
    body = {"max_tokens": 10, "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": cid, "name": "t", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": cid, "content": "ok"}]}]}
    gemini, _ = gp.anthropic_request(body, _settings(), gp.SignatureCache())
    assert "id" not in gemini["contents"][1]["parts"][0]["functionCall"]
    assert "id" not in gemini["contents"][2]["parts"][0]["functionResponse"]
    assert gemini["contents"][2]["parts"][0]["functionResponse"]["name"] == "t"


# -- Responses request -> Gemini ------------------------------------------------------------


def _responses_body() -> dict:
    return {
        "model": "fixture-gemini", "instructions": "You are Codex.", "stream": True, "store": False,
        "reasoning": {"effort": "max"}, "include": ["reasoning.encrypted_content"],
        "tools": [
            {"type": "function", "name": "exec_command", "description": "Run", "strict": False,
             "parameters": SCHEMA},
            {"type": "custom", "name": "apply_patch", "description": "Patch files",
             "format": {"type": "grammar", "syntax": "lark", "definition": "start: x"}},
            {"type": "web_search"}],
        "tool_choice": "auto", "parallel_tool_calls": True,
        "input": [
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "sandbox off"}]},
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "solve it"}]},
            {"type": "reasoning", "summary": [], "encrypted_content": None},
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "ok"}]},
            {"type": "function_call", "call_id": "call_9", "name": "exec_command",
             "arguments": "{\"command\": \"ls\"}"},
            {"type": "function_call_output", "call_id": "call_9", "output": "a.cpp\n"},
            {"type": "custom_tool_call", "call_id": "call_10", "name": "apply_patch", "input": "*** Begin"},
            {"type": "custom_tool_call_output", "call_id": "call_10", "output": "Done"},
            {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "late"}]},
        ],
    }


def test_responses_request_conversion() -> None:
    cache = gp.SignatureCache()
    cache.put("fc:call_9", "sig-9")
    gemini, notes = gp.responses_request(_responses_body(), _settings(), cache)
    assert gemini["systemInstruction"]["parts"] == [{"text": "You are Codex."}, {"text": "sandbox off"}]
    decls = gemini["tools"][0]["functionDeclarations"]
    assert decls[0] == {"name": "exec_command", "description": "Run", "parametersJsonSchema": SCHEMA}
    assert decls[1]["name"] == "apply_patch"
    assert decls[1]["parametersJsonSchema"]["required"] == ["input"]
    assert "start: x" in decls[1]["parametersJsonSchema"]["properties"]["input"]["description"]
    assert notes["custom_tools"] == {"apply_patch"}
    assert notes["dropped"] == ["tool:web_search"]
    assert gemini["toolConfig"] == {"functionCallingConfig": {"mode": "AUTO"}}
    turns = gemini["contents"]
    assert [t["role"] for t in turns] == ["user", "model", "user", "model", "user", "user"]
    assert turns[1]["parts"][0] == {"text": "ok"}
    assert turns[1]["parts"][1]["functionCall"] == {"name": "exec_command", "args": {"command": "ls"}, "id": "call_9"}
    assert turns[1]["parts"][1]["thoughtSignature"] == "sig-9"
    assert turns[2]["parts"] == [{"functionResponse": {"name": "exec_command", "id": "call_9",
                                                       "response": {"output": "a.cpp\n"}}}]
    assert turns[3]["parts"][0]["functionCall"]["args"] == {"input": "*** Begin"}
    assert turns[3]["parts"][0]["thoughtSignature"] == gp.PLACEHOLDER_SIGNATURE
    assert turns[4]["parts"][0]["functionResponse"]["name"] == "apply_patch"
    assert turns[5]["parts"] == [{"text": "late"}]  # a developer message mid-conversation
    assert gemini["generationConfig"] == {"maxOutputTokens": 65536, "thinkingConfig": {"thinkingLevel": "max"}}


# -- Gemini replies -> blocks ---------------------------------------------------------------


def test_stream_text_signature_belongs_to_the_text_block() -> None:
    cache = gp.SignatureCache()
    turn = gp.GeminiTurn(cache)
    events = [e for chunk in _chunks("stream_text.sse") for e in turn.feed(chunk)] + turn.finish()
    assert [e[0] for e in events] == ["text_start", "text_delta", "text_end"]
    assert turn.blocks[0]["text"] == "1\n2\n3\n4\n5"
    assert turn.finish_reason == "STOP"
    assert cache.get(gp.text_key("1\n2\n3\n4\n5")) == turn.blocks[0]["sig"]
    assert turn.counts() == {"promptTokenCount": 52, "cachedContentTokenCount": None,
                             "candidatesTokenCount": 13, "thoughtsTokenCount": 113}
    assert gp.anthropic_usage(turn) == {"input_tokens": 52, "cache_creation_input_tokens": 0,
                                        "cache_read_input_tokens": 0, "output_tokens": 126}
    assert gp.responses_usage(turn)["output_tokens_details"] == {"reasoning_tokens": 113}


def test_parallel_calls_keep_the_first_signature_under_its_id() -> None:
    cache = gp.SignatureCache()
    turn = gp.GeminiTurn(cache)
    for chunk in _chunks("stream_parallel_calls.sse"):
        turn.feed(chunk)
    turn.finish()
    first, second = turn.calls
    assert first["args"] == {"command": "echo a"} and second["args"] == {"command": "echo b"}
    assert cache.get("fc:" + first["id"]) == first["sig"] and first["sig"]
    assert cache.get("fc:" + second["id"]) is None
    assert gp.anthropic_stop_reason(turn) == "tool_use"
    # sent back: the real signature on the first call, nothing on the second
    body = {"max_tokens": 10, "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": gp.anthropic_content(turn)},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": c["id"], "content": "x"}
                                     for c in turn.calls]}]}
    gemini, notes = gp.anthropic_request(body, _settings(), cache)
    parts = gemini["contents"][1]["parts"]
    assert parts[0]["thoughtSignature"] == first["sig"] and "thoughtSignature" not in parts[1]
    assert notes["placeholder_signatures"] == 0


def test_signature_cache_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "sigs.jsonl"
    gp.SignatureCache(str(path)).put("fc:call_1", "sig-1")
    assert gp.SignatureCache(str(path)).get("fc:call_1") == "sig-1"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_stop_reasons_and_error_mapping() -> None:
    turn = gp.GeminiTurn(gp.SignatureCache())
    turn.feed({"candidates": [{"content": {"parts": [{"text": ""}]}, "finishReason": "MAX_TOKENS"}]})
    assert gp.anthropic_stop_reason(turn) == "max_tokens"
    message = gp.upstream_error_message(400, _fixture("error_400_missing_signature.json"))
    assert message.startswith("Function call is missing a thought_signature")
    assert gp.anthropic_error(400, message)["error"]["type"] == "invalid_request_error"
    assert gp.anthropic_error(429, "slow")["error"]["type"] == "rate_limit_error"
    assert gp.responses_error(429, "slow")["error"]["code"] == "rate_limit_exceeded"
    too_long = "The input token count (2000000) exceeds the maximum number of tokens allowed (1048576)."
    assert gp.anthropic_error(400, too_long)["error"]["message"].startswith("prompt is too long")
    assert gp.responses_error(400, too_long)["error"]["code"] == "context_length_exceeded"


# -- the HTTP layer, against a fake upstream ------------------------------------------------


class FakeUpstream:
    """Serves scripted replies: ``script[method] = (status, body bytes, seconds before body)``."""

    def __init__(self) -> None:
        self.script: dict[str, tuple[int, bytes, float]] = {}
        self.requests: list[dict[str, Any]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def do_POST(self) -> None:  # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                method = self.path.split(":")[-1].split("?")[0]
                outer.requests.append({"path": self.path, "key": self.headers.get("x-goog-api-key"),
                                       "body": body})
                status, payload, delay = outer.script[method]
                stream = "alt=sse" in self.path and status == 200
                self.send_response(status)
                self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
                self.send_header("Connection", "close")
                self.end_headers()
                if stream:
                    # the delay goes before the second event (the recorded files use \r\n)
                    cut = payload.find(b"data:", 1)
                    cut = len(payload) if cut < 0 else cut
                    self.wfile.write(payload[:cut])
                    self.wfile.flush()
                    if delay:
                        time.sleep(delay)
                    self.wfile.write(payload[cut:])
                    self.wfile.flush()
                else:
                    if delay:
                        time.sleep(delay)
                    self.wfile.write(payload)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}/api/google"


@pytest.fixture
def stack(tmp_path: Path):
    upstream = FakeUpstream()
    settings = _settings(upstream_base=upstream.base, keepalive_sec=0.2, header_wait_sec=0.1,
                         log_path=str(tmp_path / "proxy.jsonl"), debug_dir=str(tmp_path / "debug"),
                         debug_count=3)
    proxy = gp.Proxy(settings, FIXTURE_KEY, gp.SignatureCache(str(tmp_path / "sigs.jsonl")))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), gp.make_handler(proxy))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield upstream, base, tmp_path
    server.shutdown()
    upstream.server.shutdown()


def _post(url: str, body: dict) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json", "x-api-key": "placeholder"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _events(raw: bytes) -> list[tuple[str, dict]]:
    events = []
    for block in raw.decode().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
        if "event" in lines:
            events.append((lines["event"], json.loads(lines["data"])))
    return events


def _log(tmp_path: Path, n: int = 1) -> list[dict]:
    # The proxy writes its log line after the reply has gone out; wait for it.
    path = tmp_path / "proxy.jsonl"
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        lines = path.read_text().splitlines() if path.exists() else []
        if len(lines) >= n:
            break
        time.sleep(0.02)
    return [json.loads(line) for line in lines]


def test_anthropic_stream_event_sequence_and_log(stack) -> None:
    upstream, base, tmp_path = stack
    upstream.script["streamGenerateContent"] = (200, _fixture("stream_tool_call.sse"), 0.0)
    status, raw = _post(base + "/v1/messages?beta=true", _anthropic_body(max_tokens=64))
    assert status == 200
    names = [e[0] for e in _events(raw)]
    assert names[0] == "message_start" and names[-2:] == ["message_delta", "message_stop"]
    assert [n for n in names if n.startswith("content_block")] == [
        "content_block_start", "content_block_delta", "content_block_stop"]
    events = dict((n, d) for n, d in _events(raw) if n != "ping")
    block = events["content_block_start"]["content_block"]
    assert block["type"] == "tool_use" and block["name"] == "bash" and block["id"].startswith("call_")
    assert json.loads(events["content_block_delta"]["delta"]["partial_json"]) == {"command": "echo hi"}
    assert events["message_delta"]["delta"]["stop_reason"] == "tool_use"
    assert events["message_delta"]["usage"] == {"input_tokens": 101, "cache_creation_input_tokens": 0,
                                                "cache_read_input_tokens": 0, "output_tokens": 52}
    sent = upstream.requests[0]
    assert sent["key"] == FIXTURE_KEY and sent["path"].endswith(":streamGenerateContent?alt=sse")
    assert "/models/fixture-gemini:" in sent["path"]  # the launch model, not the client's alias
    record = _log(tmp_path)[0]
    assert record["client_protocol"] == "anthropic-messages" and record["stream"] is True
    assert record["upstream_status"] == 200 and record["finishReason"] == "STOP"
    assert (record["promptTokenCount"], record["candidatesTokenCount"], record["thoughtsTokenCount"]) == (101, 21, 31)
    assert record["n_tools"] == 1 and record["n_function_calls"] == 1
    # neither the key nor any text goes to the log or the debug dump
    dumped = "".join(p.read_text() for p in (tmp_path / "debug").iterdir())
    for text in ((tmp_path / "proxy.jsonl").read_text(), dumped):
        assert FIXTURE_KEY not in text and "You are Claude Code" not in text and "keep going" not in text
    assert json.loads(next((tmp_path / "debug").iterdir()).read_text())["query"] == "beta=true"


def test_responses_stream_event_sequence(stack) -> None:
    upstream, base, _ = stack
    upstream.script["streamGenerateContent"] = (200, _fixture("stream_parallel_calls.sse"), 0.0)
    status, raw = _post(base + "/v1/responses", _responses_body())
    assert status == 200
    events = _events(raw)
    names = [n for n, _ in events]
    assert names[:2] == ["response.created", "response.in_progress"]
    assert names[-1] == "response.completed"
    assert names.count("response.output_item.done") == 2
    done = [d["item"] for n, d in events if n == "response.output_item.done"]
    assert [i["type"] for i in done] == ["function_call", "function_call"]
    assert [json.loads(i["arguments"]) for i in done] == [{"command": "echo a"}, {"command": "echo b"}]
    final = events[-1][1]["response"]
    assert final["status"] == "completed" and len(final["output"]) == 2
    assert final["usage"] == {"input_tokens": 111, "input_tokens_details": {"cached_tokens": 0},
                              "output_tokens": 76, "output_tokens_details": {"reasoning_tokens": 38},
                              "total_tokens": 187}
    assert [d["sequence_number"] for _, d in events] == list(range(len(events)))


def test_custom_tool_comes_back_as_custom_tool_call(stack) -> None:
    upstream, base, _ = stack
    reply = {"candidates": [{"content": {"role": "model", "parts": [
        {"functionCall": {"name": "apply_patch", "args": {"input": "*** Begin Patch"}, "id": "call_5"},
         "thoughtSignature": "sig-5"}]}, "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 2}}
    upstream.script["generateContent"] = (200, json.dumps(reply).encode(), 0.0)
    status, raw = _post(base + "/v1/responses", {**_responses_body(), "stream": False})
    assert status == 200
    item = json.loads(raw)["output"][0]
    assert item["type"] == "custom_tool_call" and item["input"] == "*** Begin Patch"
    assert item["call_id"] == "call_5"


def test_keepalives_while_the_upstream_is_silent(stack) -> None:
    upstream, base, _ = stack
    upstream.script["streamGenerateContent"] = (200, _fixture("stream_text.sse"), 0.7)
    _, raw = _post(base + "/v1/messages", _anthropic_body())
    assert "ping" in [n for n, _ in _events(raw)]
    _, raw = _post(base + "/v1/responses", _responses_body())
    names = [n for n, _ in _events(raw)]
    assert names.count("response.in_progress") >= 2 and names[-1] == "response.completed"


def test_upstream_http_error_keeps_its_status(stack) -> None:
    upstream, base, tmp_path = stack
    upstream.script["streamGenerateContent"] = (400, _fixture("error_400_missing_signature.json"), 0.0)
    status, raw = _post(base + "/v1/messages", _anthropic_body())
    assert status == 400
    error = json.loads(raw)
    assert error["type"] == "error" and error["error"]["type"] == "invalid_request_error"
    assert "thought_signature" in error["error"]["message"]
    status, raw = _post(base + "/v1/responses", _responses_body())
    assert status == 400 and json.loads(raw)["error"]["code"] == "invalid_request_error"
    upstream.script["streamGenerateContent"] = (429, b'{"error": {"code": 429, "message": "quota"}}', 0.0)
    status, _ = _post(base + "/v1/responses", _responses_body())
    assert status == 429
    assert [r["upstream_status"] for r in _log(tmp_path, 3)] == [400, 400, 429]


def test_error_in_the_middle_of_a_stream(stack) -> None:
    upstream, base, _ = stack
    first = _fixture("stream_text.sse").splitlines()[0]  # the first data event, no finishReason
    payload = first + b"\r\n\r\n" + b'data: {"error": {"code": 503, "message": "overloaded"}}\r\n\r\n'
    upstream.script["streamGenerateContent"] = (200, payload, 0.0)
    _, raw = _post(base + "/v1/messages", _anthropic_body())
    events = _events(raw)
    assert events[-1][0] == "error" and events[-1][1]["error"]["type"] == "overloaded_error"
    _, raw = _post(base + "/v1/responses", _responses_body())
    events = _events(raw)
    assert events[-1][0] == "response.failed"
    assert events[-1][1]["response"]["error"]["code"] == "server_is_overloaded"


def test_count_tokens_health_models_and_404(stack) -> None:
    upstream, base, tmp_path = stack
    upstream.script["countTokens"] = (200, b'{"totalTokens": 42}', 0.0)
    status, raw = _post(base + "/v1/messages/count_tokens?beta=true", _anthropic_body())
    assert (status, json.loads(raw)) == (200, {"input_tokens": 42})
    sent = upstream.requests[-1]["body"]
    assert list(sent) == ["contents"]  # the gateway refuses generateContentRequest
    assert sent["contents"][0]["parts"][0] == {"text": "You are Claude Code."}
    assert _log(tmp_path)[-1]["kind"] == "count_tokens"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(base + "/healthz", timeout=5) as response:
        assert json.loads(response.read())["ok"] is True
    with opener.open(base + "/v1/models", timeout=5) as response:
        assert json.loads(response.read())["data"][0]["id"] == "fixture-gemini"
    status, raw = _post(base + "/v1/chat/completions", {})
    assert status == 404 and "error" in json.loads(raw)
    assert gp.wait_healthz(int(base.rsplit(":", 1)[1]), 5) == 0


def test_summarize_log(tmp_path: Path) -> None:
    path = tmp_path / "proxy.jsonl"
    rows = [
        {"kind": "generate", "upstream_status": 200, "promptTokenCount": 100,
         "cachedContentTokenCount": 40, "candidatesTokenCount": 10, "thoughtsTokenCount": 5,
         "finishReason": "STOP", "placeholder_signatures": 1},
        {"kind": "generate", "upstream_status": 200, "promptTokenCount": 200,
         "cachedContentTokenCount": None, "candidatesTokenCount": 20, "thoughtsTokenCount": None,
         "finishReason": "STOP"},
        {"kind": "generate", "upstream_status": 429, "promptTokenCount": None},
        {"kind": "count_tokens", "upstream_status": 200, "promptTokenCount": 999},
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n")
    s = gp.summarize_log(path)
    assert (s["promptTokenCount"], s["cachedContentTokenCount"], s["candidatesTokenCount"],
            s["thoughtsTokenCount"]) == (300, 40, 30, 5)
    assert s["n_generate"] == 3 and s["n_count_tokens"] == 1
    assert s["statuses"] == {"200": 2, "429": 1} and s["n_cached_reported"] == 1
    assert s["n_placeholder_signatures"] == 1 and s["n_ok_without_usage"] == 0
    assert gp.summarize_log(tmp_path / "missing.jsonl")["exists"] is False


def test_the_proxy_file_imports_nothing_from_the_package() -> None:
    source = Path(gp.__file__).read_text()
    assert "harness_adapters" not in source.replace("harness_adapters/common/gemini_proxy.py", "")
    assert "import yaml" not in source and "import harbor" not in source


def test_anthropic_system_message_keeps_its_place() -> None:
    body = {"max_tokens": 10, "messages": [
        {"role": "system", "content": "before"},
        {"role": "user", "content": "task"},
        {"role": "system", "content": [{"type": "text", "text": "context", "cache_control": {"type": "ephemeral"}}]}]}
    gemini, notes = gp.anthropic_request(body, _settings(), gp.SignatureCache())
    assert gemini["systemInstruction"] == {"parts": [{"text": "before"}]}
    assert gemini["contents"] == [{"role": "user", "parts": [{"text": "task"}, {"text": "context"}]}]
    assert notes["dropped"] == []


def test_namespace_tools_are_declared_and_calls_carry_the_namespace() -> None:
    inner = {"type": "function", "name": "spawn_agent", "description": "Spawn", "parameters": SCHEMA}
    body = {**_responses_body(), "tools": [
        {"type": "function", "name": "exec_command", "parameters": SCHEMA},
        {"type": "namespace", "name": "multi_agent_v1", "description": "Agents",
         "tools": [inner, {"type": "web_search"}]}]}
    gemini, notes = gp.responses_request(body, _settings(), gp.SignatureCache())
    names = [d["name"] for d in gemini["tools"][0]["functionDeclarations"]]
    assert names == ["exec_command", "spawn_agent"]
    assert notes["namespaces"] == {"spawn_agent": "multi_agent_v1"}
    assert notes["dropped"] == ["tool:multi_agent_v1/web_search"]
    writer = gp.ResponsesWriter(None, "m", set(), notes["namespaces"])
    item = writer.item(0, {"kind": "call", "name": "spawn_agent", "args": {}, "id": "call_1"})
    assert item["namespace"] == "multi_agent_v1" and item["name"] == "spawn_agent"
    assert "namespace" not in writer.item(1, {"kind": "call", "name": "exec_command", "args": {}, "id": "c"})
