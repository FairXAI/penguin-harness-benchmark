#!/usr/bin/env python3
"""Protocol conversion proxy for gemini on the gateway's Google interface (D-22).

Claude Code speaks only the Anthropic Messages API and Codex only the OpenAI Responses API;
the gateway serves gemini only on Google's native generateContent API (D-48). This proxy runs
inside the agent container, listens on 127.0.0.1 only, and turns

    POST /v1/messages               Anthropic Messages, streamed or not
    POST /v1/messages/count_tokens  -> :countTokens
    POST /v1/responses              OpenAI Responses, streamed or not
    GET  /v1/models, GET /healthz   answered locally; any other path is a JSON 404

into ``<upstream>/v1beta/models/<model>:streamGenerateContent?alt=sse`` or
``:generateContent``. A query string on the path (``?beta=true``) is ignored.

What it does and does not do (D-22):

- content passes through: system text, turns and tool schemas as given; tool schemas go in
  ``parametersJsonSchema`` unchanged (the old ``parameters`` field rejects ``$schema``). Only
  what Google's API needs is changed: tool results go in a user turn of their own, and text
  that follows them in the same client message goes in the next user turn (Gemini rejects
  text after a functionResponse in one turn); OpenAI ``custom`` tools become a function with
  one string argument ``input`` and come back as ``custom_tool_call``;
- the upstream model, ``thinkingLevel`` and ``maxOutputTokens`` come from the command line,
  never from the client's model name or thinking fields; a smaller client output cap wins;
  ``includeThoughts`` is never set;
- no retries: an upstream HTTP error goes back with the same status in the client protocol's
  error format, so the harness's own retry logic decides; an error in the middle of a stream
  becomes that protocol's error event and the stream closes;
- thought signatures: kept per function-call id (and per text block, by its sha256) in memory
  and in ``--signature-file``, and put back on the model turns the client sends again; the
  first function call of a model turn without a known signature gets a placeholder that
  Google accepts (``skip_thought_signature_validator``);
- one JSON line per upstream request in ``--log``: time, protocol, streamed or not, upstream
  status, duration, the token counts and finishReason, tool count; never a body or a header;
- while a stream waits on the upstream, a keepalive every ``--keepalive-sec``: ``ping`` on
  the Anthropic side, ``response.in_progress`` on the Responses side;
- ``--debug-dir``: the structure (types, names, lengths, top-level settings; no text) of the
  first ``--debug-count`` client requests and of what was sent upstream.

The key comes from the environment variable named by ``--key-env``, which is removed from
``os.environ`` at start; it is sent only in the ``x-goog-api-key`` header and never logged or
echoed. Standard library only, no import from the package around it: the file is uploaded
into the agent container and run on its own (``python3 -I gemini_proxy.py ...``).
``--wait-healthz`` is the client the adapters use to wait until the proxy answers.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import queue
import signal
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import zlib
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

VERSION = "1"
DEFAULT_KEY_ENV = "GEMINI_PROXY_API_KEY"
# Accepted by Google in place of a real signature (probe2 A, 2026-11-30).
PLACEHOLDER_SIGNATURE = "skip_thought_signature_validator"
# Ids the proxy made up (Gemini sent none); never sent upstream.
GENERATED_ID_PREFIX = "fcsgen_"
SAFETY_FINISH = frozenset(
    {"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII", "IMAGE_SAFETY"}
)
MAX_ERROR_MESSAGE = 2000
MAX_DUMP_VALUE = 2000

ANTHROPIC = "anthropic-messages"
ANTHROPIC_COUNT = "anthropic-count_tokens"
RESPONSES = "openai-responses"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:24]


def text_key(text: str) -> str:
    return "text:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


# -- thought signatures -----------------------------------------------------------------------


class SignatureCache:
    """Thought signatures by key: ``fc:<function call id>`` or ``text:<sha256 of the text>``.

    Every new entry is appended to ``path`` (JSON lines, 0600), so a restarted proxy still
    has the signatures of the calls its client sends back.
    """

    def __init__(self, path: str | None = None) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._map: dict[str, str] = {}
        if path and os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(record, dict):
                        key, sig = record.get("k"), record.get("s")
                        if isinstance(key, str) and isinstance(sig, str) and sig:
                            self._map[key] = sig

    def __len__(self) -> int:
        with self._lock:
            return len(self._map)

    def get(self, key: str) -> str | None:
        with self._lock:
            return self._map.get(key)

    def put(self, key: str, sig: Any) -> None:
        if not key or not isinstance(sig, str) or not sig:
            return
        with self._lock:
            if self._map.get(key) == sig:
                return
            self._map[key] = sig
            if self.path:
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"k": key, "s": sig}) + "\n")


# -- client request -> Gemini request ---------------------------------------------------------


class Contents:
    """Gemini ``contents``, built part by part.

    A model part joins the open model turn. A user part joins the open user turn, except that
    a part other than a functionResponse after a functionResponse starts a new user turn:
    Gemini rejects text after a functionResponse in one turn, and accepts text before it or
    in the next user turn (probe2 C1, C2, C3, D).
    """

    def __init__(self) -> None:
        self.turns: list[dict[str, Any]] = []

    def model(self, part: dict[str, Any]) -> None:
        if self.turns and self.turns[-1]["role"] == "model":
            self.turns[-1]["parts"].append(part)
        else:
            self.turns.append({"role": "model", "parts": [part]})

    def user(self, part: dict[str, Any]) -> None:
        last = self.turns[-1] if self.turns else None
        is_response = "functionResponse" in part
        if last is not None and last["role"] == "user" and (
            is_response or not any("functionResponse" in p for p in last["parts"])
        ):
            last["parts"].append(part)
        else:
            self.turns.append({"role": "user", "parts": [part]})


def sign_contents(turns: list[dict[str, Any]], cache: SignatureCache) -> int:
    """Put the cached signatures back on the model turns; return how many placeholders were
    needed. Ids the proxy made up are removed from what goes upstream."""
    placeholders = 0
    for turn in turns:
        first_call = True
        for part in turn["parts"]:
            call = part.get("functionCall")
            response = part.get("functionResponse")
            if isinstance(call, dict):
                cid = call.get("id")
                sig = cache.get("fc:" + cid) if isinstance(cid, str) and cid else None
                if sig:
                    part["thoughtSignature"] = sig
                elif first_call:
                    # Only the first call of a step carries a signature (probe2 B).
                    part["thoughtSignature"] = PLACEHOLDER_SIGNATURE
                    placeholders += 1
                first_call = False
                if not isinstance(cid, str) or not cid or cid.startswith(GENERATED_ID_PREFIX):
                    call.pop("id", None)
            elif isinstance(response, dict):
                rid = response.get("id")
                if not isinstance(rid, str) or not rid or rid.startswith(GENERATED_ID_PREFIX):
                    response.pop("id", None)
            elif turn["role"] == "model" and isinstance(part.get("text"), str):
                sig = cache.get(text_key(part["text"]))
                if sig:
                    part["thoughtSignature"] = sig
    return placeholders


def _gemini_body(
    proxy_settings: Any,
    contents: Contents,
    system_parts: list[dict[str, Any]],
    declarations: list[dict[str, Any]],
    tool_config: dict[str, Any] | None,
    client_cap: Any,
    sampling: dict[str, Any],
) -> dict[str, Any]:
    cap = proxy_settings.max_output_tokens
    client_cap = _count(client_cap)
    if client_cap:
        cap = min(cap, client_cap)
    generation = {
        "maxOutputTokens": cap,
        "thinkingConfig": {"thinkingLevel": proxy_settings.thinking_level},
        **sampling,
    }
    body: dict[str, Any] = {"contents": contents.turns}
    if system_parts:
        body["systemInstruction"] = {"parts": system_parts}
    if declarations:
        body["tools"] = [{"functionDeclarations": declarations}]
        if tool_config:
            body["toolConfig"] = tool_config
    body["generationConfig"] = generation
    return body


def _tool_choice(mode: str | None, name: Any = None) -> dict[str, Any] | None:
    if mode is None:
        return None
    config: dict[str, Any] = {"mode": mode}
    if isinstance(name, str) and name:
        config["allowedFunctionNames"] = [name]
    return {"functionCallingConfig": config}


def _image_from_source(source: Any) -> dict[str, Any] | None:
    if isinstance(source, dict) and source.get("type") == "base64":
        if isinstance(source.get("data"), str) and isinstance(source.get("media_type"), str):
            return {"inlineData": {"mimeType": source["media_type"], "data": source["data"]}}
    return None


def _image_from_data_url(url: Any) -> dict[str, Any] | None:
    if isinstance(url, str) and url.startswith("data:") and ";base64," in url:
        head, data = url[5:].split(";base64,", 1)
        return {"inlineData": {"mimeType": head or "application/octet-stream", "data": data}}
    return None


def anthropic_request(
    body: dict[str, Any], settings: Any, cache: SignatureCache
) -> tuple[dict[str, Any], dict[str, Any]]:
    """An Anthropic Messages request body -> (Gemini request body, notes)."""
    dropped: list[str] = []
    system_parts: list[dict[str, Any]] = []
    system = body.get("system")
    if isinstance(system, str):
        if system:
            system_parts.append({"text": system})
    elif isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and block.get("type") == "text":
                if block.get("text"):
                    system_parts.append({"text": block["text"]})
            else:
                dropped.append(f"system:{_type_name(block)}")
    messages = body.get("messages") if isinstance(body.get("messages"), list) else []
    names: dict[str, str] = {}
    for message in messages:
        if isinstance(message, dict) and isinstance(message.get("content"), list):
            for block in message["content"]:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    names[str(block.get("id"))] = str(block.get("name") or "")
    contents = Contents()
    for message in messages:
        if not isinstance(message, dict):
            continue
        role, content = message.get("role"), message.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        if not isinstance(blocks, list):
            continue
        if role == "assistant":
            for block in blocks:
                kind = _type_name(block)
                if kind == "text":
                    if block.get("text"):
                        contents.model({"text": block["text"]})
                elif kind == "tool_use":
                    args = block.get("input") if isinstance(block.get("input"), dict) else {}
                    contents.model({"functionCall": {
                        "name": str(block.get("name") or ""), "args": args, "id": block.get("id")}})
                elif kind in ("thinking", "redacted_thinking"):
                    continue  # the proxy never returns thinking blocks (includeThoughts off)
                else:
                    dropped.append(f"assistant:{kind}")
        elif role == "user":
            images: list[dict[str, Any]] = []
            for block in blocks:
                kind = _type_name(block)
                if kind == "text":
                    if block.get("text"):
                        contents.user({"text": block["text"]})
                elif kind == "image":
                    part = _image_from_source(block.get("source"))
                    if part:
                        contents.user(part)
                    else:
                        dropped.append("user:image(not base64)")
                elif kind == "tool_result":
                    text, result_images = _anthropic_tool_result(block.get("content"), dropped)
                    tid = block.get("tool_use_id")
                    key = "error" if block.get("is_error") else "output"
                    contents.user({"functionResponse": {
                        "name": names.get(str(tid), "unknown"), "id": tid,
                        "response": {key: text}}})
                    images.extend(result_images)
                else:
                    dropped.append(f"user:{kind}")
            # Images from tool results go after all of this message's results.
            for part in images:
                contents.user(part)
        elif role == "system":
            # Claude Code 2.1.332 sends a system message after the first user message
            # (gp-claude-gemini-0-1). Before the conversation it joins systemInstruction;
            # inside it, it keeps its place as user text (Gemini has no system turn), like a
            # late developer message on the Responses side.
            for block in blocks:
                if _type_name(block) != "text":
                    dropped.append(f"system_message:{_type_name(block)}")
                elif block.get("text"):
                    if contents.turns:
                        contents.user({"text": block["text"]})
                    else:
                        system_parts.append({"text": block["text"]})
        else:
            dropped.append(f"role:{role}")
    declarations: list[dict[str, Any]] = []
    for tool in body.get("tools") or []:
        if not isinstance(tool, dict):
            continue
        if tool.get("type") in (None, "custom") and isinstance(tool.get("name"), str):
            declaration: dict[str, Any] = {"name": tool["name"]}
            if tool.get("description"):
                declaration["description"] = tool["description"]
            schema = tool.get("input_schema")
            declaration["parametersJsonSchema"] = schema if isinstance(schema, dict) else {
                "type": "object"}
            declarations.append(declaration)
        else:
            dropped.append(f"tool:{tool.get('type')}")
    choice = body.get("tool_choice")
    tool_config = None
    if isinstance(choice, dict):
        mode = {"auto": "AUTO", "any": "ANY", "tool": "ANY", "none": "NONE"}.get(choice.get("type"))
        tool_config = _tool_choice(mode, choice.get("name") if choice.get("type") == "tool" else None)
    sampling: dict[str, Any] = {}
    for src, dst in (("temperature", "temperature"), ("top_p", "topP"), ("top_k", "topK"),
                     ("stop_sequences", "stopSequences")):
        if body.get(src) is not None:
            sampling[dst] = body[src]
    placeholders = sign_contents(contents.turns, cache)
    gemini = _gemini_body(settings, contents, system_parts, declarations, tool_config,
                          body.get("max_tokens"), sampling)
    return gemini, {"dropped": dropped, "placeholder_signatures": placeholders,
                    "n_tools": len(declarations), "custom_tools": set(), "namespaces": {}}


def _anthropic_tool_result(content: Any, dropped: list[str]) -> tuple[str, list[dict[str, Any]]]:
    if isinstance(content, str):
        return content, []
    texts: list[str] = []
    images: list[dict[str, Any]] = []
    for block in content if isinstance(content, list) else []:
        kind = _type_name(block)
        if kind == "text":
            texts.append(str(block.get("text") or ""))
        elif kind == "image" and _image_from_source(block.get("source")):
            images.append(_image_from_source(block.get("source")))  # type: ignore[arg-type]
        else:
            dropped.append(f"tool_result:{kind}")
    return "\n".join(texts), images


def responses_request(
    body: dict[str, Any], settings: Any, cache: SignatureCache
) -> tuple[dict[str, Any], dict[str, Any]]:
    """An OpenAI Responses request body -> (Gemini request body, notes)."""
    dropped: list[str] = []
    system_parts: list[dict[str, Any]] = []
    if isinstance(body.get("instructions"), str) and body["instructions"]:
        system_parts.append({"text": body["instructions"]})
    items = body.get("input")
    if isinstance(items, str):
        items = [{"type": "message", "role": "user", "content": items}]
    elif not isinstance(items, list):
        items = []
    names: dict[str, str] = {}
    for item in items:
        if isinstance(item, dict) and item.get("type") in ("function_call", "custom_tool_call"):
            names[str(item.get("call_id"))] = str(item.get("name") or "")
    contents = Contents()
    in_conversation = False
    images: list[dict[str, Any]] = []

    def flush_images() -> None:
        while images:
            contents.user(images.pop(0))

    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("type") or ("message" if "role" in item else None)
        if kind not in ("function_call_output", "custom_tool_call_output"):
            flush_images()
        if kind == "message":
            role = item.get("role")
            parts = _responses_parts(item.get("content"), dropped)
            if role in ("developer", "system"):
                if not in_conversation:
                    system_parts.extend(p for p in parts if "text" in p)
                else:
                    for part in parts:
                        contents.user(part)
            elif role == "user":
                in_conversation = True
                for part in parts:
                    contents.user(part)
            elif role == "assistant":
                in_conversation = True
                for part in parts:
                    contents.model(part)
            else:
                dropped.append(f"role:{role}")
        elif kind == "function_call":
            in_conversation = True
            contents.model({"functionCall": {
                "name": str(item.get("name") or ""), "args": _json_object(item.get("arguments")),
                "id": item.get("call_id")}})
        elif kind == "custom_tool_call":
            in_conversation = True
            contents.model({"functionCall": {
                "name": str(item.get("name") or ""), "args": {"input": str(item.get("input") or "")},
                "id": item.get("call_id")}})
        elif kind in ("function_call_output", "custom_tool_call_output"):
            text, result_images = _responses_output(item.get("output"), dropped)
            cid = item.get("call_id")
            contents.user({"functionResponse": {
                "name": names.get(str(cid), "unknown"), "id": cid, "response": {"output": text}}})
            images.extend(result_images)
        elif kind == "reasoning":
            continue  # the proxy never returns reasoning items (includeThoughts off)
        else:
            dropped.append(f"input:{kind}")
    flush_images()
    declarations: list[dict[str, Any]] = []
    custom: set[str] = set()
    namespaces: dict[str, str] = {}
    tools: list[Any] = []
    for tool in body.get("tools") or []:
        if isinstance(tool, dict) and tool.get("type") == "namespace":
            # Codex 0.172.0 groups its sub-agent tools in a namespace (multi_agent_v1,
            # gp-codex-gemini-0-1): each function in it is declared on its own, and a call to
            # it goes back to the client with the namespace.
            for inner in tool.get("tools") or []:
                if isinstance(inner, dict) and inner.get("type") == "function" and isinstance(
                        inner.get("name"), str):
                    namespaces[inner["name"]] = str(tool.get("name") or "")
                    tools.append(inner)
                else:
                    dropped.append(f"tool:{tool.get('name')}/{_type_name(inner)}")
        else:
            tools.append(tool)
    for tool in tools:
        if isinstance(tool, dict) and any(d["name"] == tool.get("name") for d in declarations):
            dropped.append(f"tool:duplicate name {str(tool.get('name'))[:40]}")
            continue
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            dropped.append(f"tool:{tool.get('type') if isinstance(tool, dict) else '?'}")
            continue
        declaration: dict[str, Any] = {"name": tool["name"]}
        if tool.get("description"):
            declaration["description"] = tool["description"]
        if tool.get("type") == "function":
            schema = tool.get("parameters")
            declaration["parametersJsonSchema"] = schema if isinstance(schema, dict) else {
                "type": "object", "properties": {}}
        elif tool.get("type") == "custom":
            custom.add(tool["name"])
            declaration["parametersJsonSchema"] = {
                "type": "object",
                "properties": {"input": {"type": "string",
                                         "description": _custom_input_note(tool.get("format"))}},
                "required": ["input"],
            }
        else:
            dropped.append(f"tool:{tool.get('type')}")
            continue
        declarations.append(declaration)
    choice = body.get("tool_choice")
    tool_config = None
    if isinstance(choice, str):
        tool_config = _tool_choice({"auto": "AUTO", "none": "NONE", "required": "ANY"}.get(choice))
    elif isinstance(choice, dict) and choice.get("type") in ("function", "custom"):
        tool_config = _tool_choice("ANY", choice.get("name"))
    sampling: dict[str, Any] = {}
    for src, dst in (("temperature", "temperature"), ("top_p", "topP")):
        if body.get(src) is not None:
            sampling[dst] = body[src]
    placeholders = sign_contents(contents.turns, cache)
    gemini = _gemini_body(settings, contents, system_parts, declarations, tool_config,
                          body.get("max_output_tokens"), sampling)
    return gemini, {"dropped": dropped, "placeholder_signatures": placeholders,
                    "n_tools": len(declarations), "custom_tools": custom,
                    "namespaces": namespaces}


def _custom_input_note(fmt: Any) -> str:
    if isinstance(fmt, dict) and fmt.get("type") == "grammar" and fmt.get("definition"):
        return (f"The raw input of this tool, as plain text (not JSON), in this "
                f"{fmt.get('syntax') or ''} grammar:\n{fmt['definition']}")
    return "The raw input of this tool, as plain text (not JSON)."


def _json_object(arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, dict):
        return arguments
    try:
        value = json.loads(arguments) if isinstance(arguments, str) and arguments else {}
    except ValueError:
        return {"arguments": arguments}
    return value if isinstance(value, dict) else {"arguments": value}


def _responses_parts(content: Any, dropped: list[str]) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"text": content}] if content else []
    parts: list[dict[str, Any]] = []
    for block in content if isinstance(content, list) else []:
        kind = _type_name(block)
        if kind in ("input_text", "output_text", "text"):
            if block.get("text"):
                parts.append({"text": block["text"]})
        elif kind == "refusal":
            if block.get("refusal"):
                parts.append({"text": block["refusal"]})
        elif kind == "input_image" and _image_from_data_url(block.get("image_url")):
            parts.append(_image_from_data_url(block.get("image_url")))  # type: ignore[arg-type]
        else:
            dropped.append(f"content:{kind}")
    return parts


def _responses_output(output: Any, dropped: list[str]) -> tuple[str, list[dict[str, Any]]]:
    if isinstance(output, str):
        return output, []
    if isinstance(output, list):
        texts, images = [], []
        for block in output:
            kind = _type_name(block)
            if kind in ("input_text", "output_text", "text"):
                texts.append(str(block.get("text") or ""))
            elif kind == "input_image" and _image_from_data_url(block.get("image_url")):
                images.append(_image_from_data_url(block.get("image_url")))
            else:
                dropped.append(f"output:{kind}")
        return "\n".join(texts), images  # type: ignore[return-value]
    return json.dumps(output, ensure_ascii=False), []


def _type_name(block: Any) -> str:
    return str(block.get("type")) if isinstance(block, dict) else type(block).__name__


# -- Gemini response -> text blocks and calls -------------------------------------------------


class GeminiTurn:
    """Folds Gemini response chunks into an ordered list of text blocks and function calls.

    ``feed`` returns events for a streaming writer: ``("text_start", i)``,
    ``("text_delta", i, text)``, ``("text_end", i)``, ``("call", i)``, where ``i`` indexes
    ``blocks``. Thought parts are skipped. A signature on a function-call part is stored
    under its id; a signature on a text part (often an empty one at the end) belongs to the
    text block before it, or else to the first call if that has none.
    """

    def __init__(self, cache: SignatureCache) -> None:
        self.cache = cache
        self.blocks: list[dict[str, Any]] = []
        self.finish_reason: str | None = None
        self.usage: dict[str, Any] | None = None
        self.skipped: list[str] = []
        self._open_text: int | None = None

    @property
    def calls(self) -> list[dict[str, Any]]:
        return [b for b in self.blocks if b["kind"] == "call"]

    def feed(self, chunk: Any) -> list[tuple[Any, ...]]:
        events: list[tuple[Any, ...]] = []
        if not isinstance(chunk, dict):
            return events
        usage = chunk.get("usageMetadata")
        if isinstance(usage, dict) and "promptTokenCount" in usage:
            self.usage = usage
        feedback = chunk.get("promptFeedback")
        if isinstance(feedback, dict) and feedback.get("blockReason"):
            self.finish_reason = f"PROMPT_BLOCKED:{feedback['blockReason']}"
        candidates = chunk.get("candidates")
        if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
            return events
        candidate = candidates[0]
        if candidate.get("finishReason"):
            self.finish_reason = str(candidate["finishReason"])
        content = candidate.get("content") if isinstance(candidate.get("content"), dict) else {}
        for part in content.get("parts") or []:
            if not isinstance(part, dict) or part.get("thought"):
                continue
            sig = part.get("thoughtSignature") if isinstance(part.get("thoughtSignature"), str) else None
            call = part.get("functionCall")
            if isinstance(call, dict):
                events += self._close_text()
                cid = call.get("id") if isinstance(call.get("id"), str) and call.get("id") else (
                    new_id(GENERATED_ID_PREFIX))
                args = call.get("args") if isinstance(call.get("args"), dict) else {}
                self.blocks.append({"kind": "call", "name": str(call.get("name") or ""),
                                    "args": args, "id": cid, "sig": sig})
                if sig:
                    self.cache.put("fc:" + cid, sig)
                events.append(("call", len(self.blocks) - 1))
            elif isinstance(part.get("text"), str):
                text = part["text"]
                if text:
                    if self._open_text is None:
                        self.blocks.append({"kind": "text", "text": "", "sig": None})
                        self._open_text = len(self.blocks) - 1
                        events.append(("text_start", self._open_text))
                    self.blocks[self._open_text]["text"] += text
                    events.append(("text_delta", self._open_text, text))
                if sig:
                    self._text_signature(sig)
            else:
                self.skipped.append(",".join(sorted(k for k in part if k != "thoughtSignature")))
        return events

    def _text_signature(self, sig: str) -> None:
        for block in reversed(self.blocks):
            if block["kind"] == "text":
                block["sig"] = sig
                return
        calls = self.calls
        if calls and not calls[0]["sig"]:
            calls[0]["sig"] = sig
            self.cache.put("fc:" + calls[0]["id"], sig)

    def _close_text(self) -> list[tuple[Any, ...]]:
        if self._open_text is None:
            return []
        index, self._open_text = self._open_text, None
        return [("text_end", index)]

    def finish(self) -> list[tuple[Any, ...]]:
        events = self._close_text()
        for block in self.blocks:
            if block["kind"] == "text" and block["sig"]:
                self.cache.put(text_key(block["text"]), block["sig"])
        return events

    def counts(self) -> dict[str, int | None]:
        usage = self.usage or {}
        return {name: _count(usage.get(name)) for name in (
            "promptTokenCount", "cachedContentTokenCount", "candidatesTokenCount",
            "thoughtsTokenCount")}


def _usage_numbers(turn: GeminiTurn) -> tuple[int, int, int, int]:
    counts = turn.counts()
    prompt = counts["promptTokenCount"] or 0
    cached = counts["cachedContentTokenCount"] or 0
    candidates = counts["candidatesTokenCount"] or 0
    thoughts = counts["thoughtsTokenCount"] or 0
    return prompt, cached, candidates, thoughts


def anthropic_usage(turn: GeminiTurn) -> dict[str, int]:
    prompt, cached, candidates, thoughts = _usage_numbers(turn)
    return {"input_tokens": max(prompt - cached, 0), "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": cached, "output_tokens": candidates + thoughts}


def responses_usage(turn: GeminiTurn) -> dict[str, Any]:
    prompt, cached, candidates, thoughts = _usage_numbers(turn)
    return {"input_tokens": prompt, "input_tokens_details": {"cached_tokens": cached},
            "output_tokens": candidates + thoughts,
            "output_tokens_details": {"reasoning_tokens": thoughts},
            "total_tokens": prompt + candidates + thoughts}


def anthropic_stop_reason(turn: GeminiTurn) -> str:
    if turn.calls:
        return "tool_use"
    if turn.finish_reason == "MAX_TOKENS":
        return "max_tokens"
    if turn.finish_reason in SAFETY_FINISH or str(turn.finish_reason).startswith("PROMPT_BLOCKED"):
        return "refusal"
    return "end_turn"


def anthropic_content(turn: GeminiTurn) -> list[dict[str, Any]]:
    content = []
    for block in turn.blocks:
        if block["kind"] == "text":
            content.append({"type": "text", "text": block["text"]})
        else:
            content.append({"type": "tool_use", "id": block["id"], "name": block["name"],
                            "input": block["args"]})
    return content


# -- errors -----------------------------------------------------------------------------------


def upstream_error_message(status: int, raw: bytes) -> str:
    """The message of a Google error body ``{"error": {"code", "message", "status"}}``."""
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        data = None
    if isinstance(data, list) and data:
        data = data[0]
    if isinstance(data, dict) and isinstance(data.get("error"), dict):
        message = data["error"].get("message")
        if isinstance(message, str) and message:
            return message[:MAX_ERROR_MESSAGE]
    text = raw.decode("utf-8", "replace").strip()
    return text[:MAX_ERROR_MESSAGE] or f"upstream HTTP {status}"


def _too_long(message: str) -> bool:
    lower = message.lower()
    return "exceeds the maximum number of tokens" in lower or (
        "token count" in lower and "exceed" in lower)


ANTHROPIC_ERROR_TYPES = {400: "invalid_request_error", 401: "authentication_error",
                         403: "permission_error", 404: "not_found_error",
                         413: "request_too_large", 429: "rate_limit_error",
                         500: "api_error", 503: "overloaded_error", 529: "overloaded_error"}


def anthropic_error(status: int, message: str) -> dict[str, Any]:
    if status == 400 and _too_long(message):
        # Claude Code recognises an over-long prompt by this wording.
        message = f"prompt is too long: {message}"
    return {"type": "error", "error": {
        "type": ANTHROPIC_ERROR_TYPES.get(status, "api_error"), "message": message}}


def responses_error_code(status: int, message: str) -> str:
    if status == 400 and _too_long(message):
        return "context_length_exceeded"
    if status == 429:
        return "rate_limit_exceeded"
    if status == 503:
        return "server_is_overloaded"
    if status >= 500:
        return "server_error"
    return {400: "invalid_request_error", 401: "invalid_api_key", 403: "permission_denied",
            404: "model_not_found"}.get(status, "upstream_error")


def responses_error(status: int, message: str) -> dict[str, Any]:
    kind = "server_error" if status >= 500 else "invalid_request_error"
    return {"error": {"message": message, "type": kind, "param": None,
                      "code": responses_error_code(status, message)}}


# -- writers: one per client protocol ---------------------------------------------------------


class AnthropicWriter:
    """Anthropic Messages responses and SSE events."""

    def __init__(self, handler: Any, model: str) -> None:
        self.h = handler
        self.model = model
        self.id = new_id("msg_")

    def _message(self, content: list[Any], stop_reason: str | None, usage: dict[str, int]) -> dict[str, Any]:
        return {"id": self.id, "type": "message", "role": "assistant", "model": self.model,
                "content": content, "stop_reason": stop_reason, "stop_sequence": None,
                "usage": usage}

    def http_error(self, status: int, message: str) -> None:
        self.h.send_json(status, anthropic_error(status, message))

    def start(self) -> None:
        self.h.start_sse()
        zero = {"input_tokens": 0, "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 0, "output_tokens": 0}
        self.h.sse("message_start", {"type": "message_start",
                                     "message": self._message([], None, zero)})

    def keepalive(self) -> None:
        self.h.sse("ping", {"type": "ping"})

    def event(self, event: tuple[Any, ...], turn: GeminiTurn) -> None:
        kind, index = event[0], event[1]
        block = turn.blocks[index]
        if kind == "text_start":
            self.h.sse("content_block_start", {"type": "content_block_start", "index": index,
                                               "content_block": {"type": "text", "text": ""}})
        elif kind == "text_delta":
            self.h.sse("content_block_delta", {"type": "content_block_delta", "index": index,
                                               "delta": {"type": "text_delta", "text": event[2]}})
        elif kind == "text_end":
            self.h.sse("content_block_stop", {"type": "content_block_stop", "index": index})
        elif kind == "call":
            self.h.sse("content_block_start", {"type": "content_block_start", "index": index,
                                               "content_block": {"type": "tool_use", "id": block["id"],
                                                                 "name": block["name"], "input": {}}})
            self.h.sse("content_block_delta", {"type": "content_block_delta", "index": index,
                                               "delta": {"type": "input_json_delta",
                                                         "partial_json": json.dumps(block["args"], ensure_ascii=False)}})
            self.h.sse("content_block_stop", {"type": "content_block_stop", "index": index})

    def finish(self, turn: GeminiTurn) -> None:
        self.h.sse("message_delta", {"type": "message_delta",
                                     "delta": {"stop_reason": anthropic_stop_reason(turn),
                                               "stop_sequence": None},
                                     "usage": anthropic_usage(turn)})
        self.h.sse("message_stop", {"type": "message_stop"})

    def stream_error(self, status: int, message: str) -> None:
        self.h.sse("error", anthropic_error(status, message))

    def unary(self, turn: GeminiTurn) -> None:
        self.h.send_json(200, self._message(anthropic_content(turn), anthropic_stop_reason(turn),
                                            anthropic_usage(turn)))


class ResponsesWriter:
    """OpenAI Responses responses and SSE events."""

    def __init__(self, handler: Any, model: str, custom_tools: set[str],
                 namespaces: dict[str, str] | None = None) -> None:
        self.h = handler
        self.model = model
        self.custom = custom_tools
        self.namespaces = namespaces or {}
        self.id = new_id("resp_")
        self.created = int(time.time())
        self.seq = 0
        self.item_ids: dict[int, str] = {}

    def _response(self, status: str, output: list[Any] | None = None,
                  usage: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        return {"id": self.id, "object": "response", "created_at": self.created,
                "status": status, "model": self.model, "output": output or [],
                "usage": usage, "error": None, "incomplete_details": None, **extra}

    def _send(self, kind: str, **fields: Any) -> None:
        self.h.sse(kind, {"type": kind, "sequence_number": self.seq, **fields})
        self.seq += 1

    def _item_id(self, index: int, block: dict[str, Any]) -> str:
        if index not in self.item_ids:
            if block["kind"] == "text":
                prefix = "msg_"
            else:
                prefix = "ctc_" if block["name"] in self.custom else "fc_"
            self.item_ids[index] = new_id(prefix)
        return self.item_ids[index]

    def item(self, index: int, block: dict[str, Any], done: bool = True) -> dict[str, Any]:
        item_id = self._item_id(index, block)
        status = "completed" if done else "in_progress"
        if block["kind"] == "text":
            content = [{"type": "output_text", "text": block["text"], "annotations": []}] if done else []
            return {"id": item_id, "type": "message", "status": status, "role": "assistant",
                    "content": content}
        if block["name"] in self.custom:
            raw = block["args"].get("input")
            text = raw if isinstance(raw, str) else json.dumps(block["args"], ensure_ascii=False)
            return {"id": item_id, "type": "custom_tool_call", "status": status,
                    "call_id": block["id"], "name": block["name"], "input": text if done else ""}
        arguments = json.dumps(block["args"], ensure_ascii=False)
        item = {"id": item_id, "type": "function_call", "status": status, "call_id": block["id"],
                "name": block["name"], "arguments": arguments if done else ""}
        if block["name"] in self.namespaces:
            item["namespace"] = self.namespaces[block["name"]]
        return item

    def http_error(self, status: int, message: str) -> None:
        self.h.send_json(status, responses_error(status, message))

    def start(self) -> None:
        self.h.start_sse()
        self._send("response.created", response=self._response("in_progress"))
        self._send("response.in_progress", response=self._response("in_progress"))

    def keepalive(self) -> None:
        self._send("response.in_progress", response=self._response("in_progress"))

    def event(self, event: tuple[Any, ...], turn: GeminiTurn) -> None:
        kind, index = event[0], event[1]
        block = turn.blocks[index]
        item_id = self._item_id(index, block)
        part_ref = {"item_id": item_id, "output_index": index, "content_index": 0}
        if kind == "text_start":
            self._send("response.output_item.added", output_index=index,
                       item=self.item(index, block, done=False))
            self._send("response.content_part.added", **part_ref,
                       part={"type": "output_text", "text": "", "annotations": []})
        elif kind == "text_delta":
            self._send("response.output_text.delta", **part_ref, delta=event[2])
        elif kind == "text_end":
            self._send("response.output_text.done", **part_ref, text=block["text"])
            self._send("response.content_part.done", **part_ref,
                       part={"type": "output_text", "text": block["text"], "annotations": []})
            self._send("response.output_item.done", output_index=index, item=self.item(index, block))
        elif kind == "call":
            done = self.item(index, block)
            self._send("response.output_item.added", output_index=index,
                       item=self.item(index, block, done=False))
            if done["type"] == "custom_tool_call":
                self._send("response.custom_tool_call_input.delta", item_id=item_id,
                           output_index=index, delta=done["input"])
                self._send("response.custom_tool_call_input.done", item_id=item_id,
                           output_index=index, input=done["input"])
            else:
                self._send("response.function_call_arguments.delta", item_id=item_id,
                           output_index=index, delta=done["arguments"])
                self._send("response.function_call_arguments.done", item_id=item_id,
                           output_index=index, arguments=done["arguments"])
            self._send("response.output_item.done", output_index=index, item=done)

    def _final(self, turn: GeminiTurn) -> dict[str, Any]:
        output = [self.item(i, b) for i, b in enumerate(turn.blocks)]
        if turn.finish_reason == "MAX_TOKENS":
            return self._response("incomplete", output, responses_usage(turn),
                                  incomplete_details={"reason": "max_output_tokens"})
        return self._response("completed", output, responses_usage(turn))

    def finish(self, turn: GeminiTurn) -> None:
        final = self._final(turn)
        kind = "response.incomplete" if final["status"] == "incomplete" else "response.completed"
        self._send(kind, response=final)

    def stream_error(self, status: int, message: str) -> None:
        failed = self._response("failed")
        failed["error"] = {"code": responses_error_code(status, message), "message": message}
        self._send("response.failed", response=failed)

    def unary(self, turn: GeminiTurn) -> None:
        self.h.send_json(200, self._final(turn))


# -- the proxy --------------------------------------------------------------------------------


class Settings:
    def __init__(self, **values: Any) -> None:
        self.upstream_base: str = values["upstream_base"].rstrip("/")
        self.model: str = values["model"]
        self.thinking_level: str = values["thinking_level"]
        self.max_output_tokens: int = values["max_output_tokens"]
        self.keepalive_sec: float = values.get("keepalive_sec", 15.0)
        self.header_wait_sec: float = values.get("header_wait_sec", 10.0)
        self.upstream_timeout_sec: float = values.get("upstream_timeout_sec", 1800.0)
        self.log_path: str | None = values.get("log_path")
        self.debug_dir: str | None = values.get("debug_dir")
        self.debug_count: int = values.get("debug_count", 0)


class _UpstreamFailure(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class Proxy:
    def __init__(self, settings: Settings, key: str, cache: SignatureCache) -> None:
        self.s = settings
        self._key = key
        self.cache = cache
        self._log_lock = threading.Lock()
        self._dump_lock = threading.Lock()
        self._dumped = 0
        self._opener = urllib.request.build_opener()

    # upstream

    def open_upstream(self, method: str, body: dict[str, Any], stream: bool) -> Any:
        url = f"{self.s.upstream_base}/v1beta/models/{self.s.model}:{method}"
        if stream:
            url += "?alt=sse"
        request = urllib.request.Request(
            url, data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json",
                     "Accept": "text/event-stream" if stream else "application/json",
                     "x-goog-api-key": self._key})
        return self._opener.open(request, timeout=self.s.upstream_timeout_sec)

    @staticmethod
    def _failure(exc: BaseException) -> _UpstreamFailure:
        if isinstance(exc, urllib.error.HTTPError):
            try:
                raw = exc.read()
            except Exception:
                raw = b""
            return _UpstreamFailure(exc.code, upstream_error_message(exc.code, raw))
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (socket.timeout, TimeoutError)) or isinstance(exc, (socket.timeout, TimeoutError)):
            return _UpstreamFailure(504, "upstream timed out")
        return _UpstreamFailure(502, f"upstream connection failed ({type(exc).__name__})")

    # logging

    def log(self, record: dict[str, Any]) -> None:
        if not self.s.log_path:
            return
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._log_lock:
            with open(self.s.log_path, "a", encoding="utf-8") as handle:
                handle.write(line)

    def dump(self, protocol: str, handler: Any, body: dict[str, Any],
             gemini: dict[str, Any] | None, notes: dict[str, Any] | None) -> None:
        if not self.s.debug_dir or self._dumped >= self.s.debug_count:
            return
        with self._dump_lock:
            if self._dumped >= self.s.debug_count:
                return
            self._dumped += 1
            number = self._dumped
        split = urlsplit(handler.path)
        shape = {
            "protocol": protocol, "path": split.path, "query": split.query,
            "header_names": sorted({name.lower() for name in handler.headers.keys()}),
            "request": request_shape(body),
            "upstream": gemini_shape(gemini) if gemini else None,
            "dropped": (notes or {}).get("dropped"),
        }
        os.makedirs(self.s.debug_dir, exist_ok=True)
        path = os.path.join(self.s.debug_dir, f"request-{number:02d}-{protocol}.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(shape, handle, indent=1, ensure_ascii=False)

    # requests

    def _record(self, protocol: str, kind: str, stream: bool, notes: dict[str, Any]) -> dict[str, Any]:
        return {"ts": now_iso(), "client_protocol": protocol, "kind": kind, "stream": stream,
                "upstream_status": None, "duration_ms": None, "promptTokenCount": None,
                "cachedContentTokenCount": None, "candidatesTokenCount": None,
                "thoughtsTokenCount": None, "finishReason": None,
                "n_tools": notes.get("n_tools", 0), "n_function_calls": None,
                "placeholder_signatures": notes.get("placeholder_signatures", 0),
                "dropped": sorted(set(notes.get("dropped") or [])), "skipped_parts": [],
                "error": None, "client_disconnected": False}

    def generate(self, handler: Any, protocol: str, gemini: dict[str, Any],
                 notes: dict[str, Any], stream: bool, writer: Any) -> None:
        record = self._record(protocol, "generate", stream, notes)
        turn = GeminiTurn(self.cache)
        start = time.monotonic()
        try:
            if stream:
                self._stream(gemini, writer, turn, record)
            else:
                self._unary(gemini, writer, turn, record)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            record["client_disconnected"] = True
        finally:
            record["duration_ms"] = int((time.monotonic() - start) * 1000)
            record.update(turn.counts())
            record["finishReason"] = turn.finish_reason
            record["n_function_calls"] = len(turn.calls)
            record["skipped_parts"] = sorted(set(turn.skipped))
            self.log(record)

    def _unary(self, gemini: dict[str, Any], writer: Any, turn: GeminiTurn,
               record: dict[str, Any]) -> None:
        try:
            with self.open_upstream("generateContent", gemini, stream=False) as response:
                record["upstream_status"] = response.status
                raw = response.read()
        except Exception as exc:  # an HTTP error status or a network error
            failure = self._failure(exc)
            if isinstance(exc, urllib.error.HTTPError):
                record["upstream_status"] = failure.status
            record["error"] = failure.message[:300]
            writer.http_error(failure.status, failure.message)
            return
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            record["error"] = "upstream reply is not JSON"
            writer.http_error(502, "upstream reply is not JSON")
            return
        turn.feed(data)
        turn.finish()
        writer.unary(turn)

    def _stream(self, gemini: dict[str, Any], writer: Any, turn: GeminiTurn,
                record: dict[str, Any]) -> None:
        items: queue.Queue[tuple[Any, ...]] = queue.Queue()
        holder: dict[str, Any] = {}
        stop = threading.Event()

        def worker() -> None:
            try:
                response = self.open_upstream("streamGenerateContent", gemini, stream=True)
            except Exception as exc:
                items.put(("fail", self._failure(exc), isinstance(exc, urllib.error.HTTPError)))
                return
            holder["response"] = response
            items.put(("open", response.status))
            try:
                for data in iter_sse(response):
                    if stop.is_set():
                        break
                    try:
                        chunk = json.loads(data)
                    except ValueError:
                        items.put(("fail", _UpstreamFailure(502, "upstream event is not JSON"), False))
                        return
                    items.put(("chunk", chunk))
                items.put(("end",))
            except Exception as exc:
                items.put(("fail", self._failure(exc), False))
            finally:
                try:
                    response.close()
                except Exception:
                    pass

        threading.Thread(target=worker, name="upstream", daemon=True).start()
        committed = False
        deadline = time.monotonic() + self.s.header_wait_sec
        try:
            while True:
                wait = max(0.0, deadline - time.monotonic()) if not committed else self.s.keepalive_sec
                try:
                    item = items.get(timeout=wait)
                except queue.Empty:
                    if committed:
                        writer.keepalive()
                    else:
                        writer.start()
                        committed = True
                    continue
                kind = item[0]
                if kind == "open":
                    record["upstream_status"] = item[1]
                    if not committed:
                        writer.start()
                        committed = True
                elif kind == "chunk":
                    chunk = item[1]
                    if isinstance(chunk, dict) and isinstance(chunk.get("error"), dict):
                        error = chunk["error"]
                        status = error.get("code") if isinstance(error.get("code"), int) else 500
                        message = str(error.get("message") or "upstream error")[:MAX_ERROR_MESSAGE]
                        record["error"] = f"in stream: {message[:300]}"
                        writer.stream_error(status, message)
                        return
                    for event in turn.feed(chunk):
                        writer.event(event, turn)
                elif kind == "end":
                    for event in turn.finish():
                        writer.event(event, turn)
                    writer.finish(turn)
                    return
                elif kind == "fail":
                    failure, is_http = item[1], item[2]
                    if is_http:
                        record["upstream_status"] = failure.status
                    record["error"] = failure.message[:300]
                    if committed:
                        writer.stream_error(failure.status, failure.message)
                    else:
                        writer.http_error(failure.status, failure.message)
                    return
        finally:
            stop.set()
            response = holder.get("response")
            if response is not None:
                try:
                    response.close()
                except Exception:
                    pass

    def count_tokens(self, handler: Any, body: dict[str, Any]) -> None:
        gemini, notes = anthropic_request(body, self.s, self.cache)
        self.dump(ANTHROPIC_COUNT, handler, body, gemini, notes)
        # The gateway's countTokens takes ``contents`` only ("Unknown name generateContentRequest",
        # live_proxy.txt 2026-11-30), so the count is approximate: the system text is counted
        # as a leading user turn and tool declarations are not counted.
        system = (gemini.get("systemInstruction") or {}).get("parts") or []
        request = {"contents": ([{"role": "user", "parts": system}] if system else []) + gemini["contents"]}
        record = self._record(ANTHROPIC_COUNT, "count_tokens", False, notes)
        start = time.monotonic()
        try:
            with self.open_upstream("countTokens", request, False) as response:
                record["upstream_status"] = response.status
                data = json.loads(response.read().decode("utf-8", "replace"))
            total = _count(data.get("totalTokens")) if isinstance(data, dict) else None
            if total is None:
                raise _UpstreamFailure(502, "upstream countTokens reply has no totalTokens")
            record["promptTokenCount"] = total
            handler.send_json(200, {"input_tokens": total})
        except Exception as exc:
            failure = exc if isinstance(exc, _UpstreamFailure) else self._failure(exc)
            if isinstance(exc, urllib.error.HTTPError):
                record["upstream_status"] = failure.status
            record["error"] = failure.message[:300]
            try:
                handler.send_json(failure.status, anthropic_error(failure.status, failure.message))
            except (BrokenPipeError, ConnectionResetError):
                record["client_disconnected"] = True
        finally:
            record["duration_ms"] = int((time.monotonic() - start) * 1000)
            self.log(record)


def iter_sse(lines: Any):
    """The data of each server-sent event (``data:`` lines joined), from an iterable of bytes."""
    data: list[str] = []
    for raw in lines:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if not line:
            if data:
                yield "\n".join(data)
                data = []
            continue
        if line.startswith("data:"):
            value = line[5:]
            data.append(value[1:] if value.startswith(" ") else value)
    if data:
        yield "\n".join(data)


# -- debug shapes (no text) -------------------------------------------------------------------


def _small(value: Any) -> Any:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return value if len(text) <= MAX_DUMP_VALUE else f"<{type(value).__name__}, {len(text)} chars as JSON>"


def _block_shape(block: Any) -> Any:
    if isinstance(block, str):
        return {"str_len": len(block)}
    if not isinstance(block, dict):
        return type(block).__name__
    shape: dict[str, Any] = {"type": block.get("type"), "keys": sorted(block)}
    for key in ("text", "input", "arguments", "output", "content", "refusal"):
        value = block.get(key)
        if isinstance(value, str):
            shape[f"{key}_len"] = len(value)
        elif isinstance(value, list):
            shape[key] = [_block_shape(b) for b in value[:8]]
    for key in ("role", "name", "is_error", "cache_control", "status"):
        if key in block:
            shape[key] = block[key]
    return shape


def request_shape(body: dict[str, Any]) -> dict[str, Any]:
    shape: dict[str, Any] = {}
    for key, value in body.items():
        if key in ("messages", "input"):
            items = value if isinstance(value, list) else [value]
            picked = items if len(items) <= 8 else items[:4] + items[-4:]
            shape[key] = {"count": len(items), "first_and_last": [_block_shape(i) for i in picked]}
        elif key in ("system", "instructions"):
            shape[key] = ([_block_shape(b) for b in value] if isinstance(value, list)
                          else _block_shape(value))
        elif key == "tools" and isinstance(value, list):
            shape[key] = [{
                "type": t.get("type"), "name": t.get("name"),
                "description_len": len(t.get("description") or ""),
                "schema_keys": sorted((t.get("input_schema") or t.get("parameters") or {}).keys()),
                "format": _small(t.get("format")) if "format" in t else None,
                "keys": sorted(t),
                "inner": [(i.get("type"), i.get("name")) for i in t["tools"] if isinstance(i, dict)]
                if isinstance(t.get("tools"), list) else None,
            } if isinstance(t, dict) else type(t).__name__ for t in value]
        else:
            shape[key] = _small(value)
    return shape


def gemini_shape(body: dict[str, Any]) -> dict[str, Any]:
    turns = body.get("contents") or []
    return {
        "generationConfig": body.get("generationConfig"),
        "toolConfig": body.get("toolConfig"),
        "n_system_parts": len((body.get("systemInstruction") or {}).get("parts") or []),
        "n_function_declarations": sum(len(t.get("functionDeclarations") or []) for t in body.get("tools") or []),
        "turns": [{"role": t["role"], "parts": [
            ",".join(sorted(k for k in p)) for p in t["parts"]]} for t in turns[:6] + (
            turns[-6:] if len(turns) > 12 else turns[6:])],
        "n_turns": len(turns),
    }


# -- HTTP -------------------------------------------------------------------------------------


class _BadRequest(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def make_handler(proxy: Proxy) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = f"fcs-gemini-proxy/{VERSION}"
        sys_version = ""

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 (stdlib name)
            sys.stderr.write(f"{now_iso()} {format % args}\n")

        def send_json(self, status: int, obj: Any) -> None:
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            self.wfile.flush()

        def start_sse(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

        def sse(self, event: str, obj: Any) -> None:
            data = json.dumps(obj, ensure_ascii=False)
            self.wfile.write(f"event: {event}\ndata: {data}\n\n".encode("utf-8"))
            self.wfile.flush()

        def _read_body(self) -> dict[str, Any]:
            if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                raw = b""
                while True:
                    size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                    if size == 0:
                        while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                            pass
                        break
                    raw += self.rfile.read(size)
                    self.rfile.readline()
            else:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            encoding = (self.headers.get("Content-Encoding") or "").strip().lower()
            try:
                if encoding == "gzip":
                    raw = gzip.decompress(raw)
                elif encoding == "deflate":
                    raw = zlib.decompress(raw)
                elif encoding == "zstd":
                    try:
                        from compression import zstd  # Python 3.14+
                    except ImportError:
                        raise _BadRequest(415, "zstd request bodies need Python 3.14") from None
                    raw = zstd.decompress(raw)
                elif encoding not in ("", "identity"):
                    raise _BadRequest(415, f"unsupported Content-Encoding {encoding[:40]}")
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, OSError, zlib.error) as exc:
                raise _BadRequest(400, f"request body is not JSON ({type(exc).__name__})") from None
            if not isinstance(body, dict):
                raise _BadRequest(400, "request body is not a JSON object")
            return body

        def do_GET(self) -> None:  # noqa: N802 (stdlib name)
            path = urlsplit(self.path).path.rstrip("/")
            if path == "/healthz":
                self.send_json(200, {"ok": True, "version": VERSION, "model": proxy.s.model})
            elif path in ("/v1/models", "/models"):
                self.send_json(200, {"object": "list", "data": [
                    {"id": proxy.s.model, "object": "model", "created": 0,
                     "owned_by": "fcs-gemini-proxy"}]})
            else:
                self.send_json(404, {"error": {"type": "not_found_error",
                                               "message": f"no route GET {path[:80]}"}})

        def do_POST(self) -> None:  # noqa: N802 (stdlib name)
            path = urlsplit(self.path).path.rstrip("/")
            anthropic = path.startswith("/v1/messages")
            try:
                body = self._read_body()
            except _BadRequest as exc:
                error = anthropic_error(exc.status, exc.message) if anthropic else responses_error(
                    exc.status, exc.message)
                self.send_json(exc.status, error)
                return
            try:
                if path == "/v1/messages":
                    gemini, notes = anthropic_request(body, proxy.s, proxy.cache)
                    proxy.dump(ANTHROPIC, self, body, gemini, notes)
                    writer = AnthropicWriter(self, str(body.get("model") or proxy.s.model))
                    proxy.generate(self, ANTHROPIC, gemini, notes, bool(body.get("stream")), writer)
                elif path == "/v1/messages/count_tokens":
                    proxy.count_tokens(self, body)
                elif path in ("/v1/responses", "/responses"):
                    gemini, notes = responses_request(body, proxy.s, proxy.cache)
                    proxy.dump(RESPONSES, self, body, gemini, notes)
                    writer = ResponsesWriter(self, str(body.get("model") or proxy.s.model),
                                             notes["custom_tools"], notes["namespaces"])
                    proxy.generate(self, RESPONSES, gemini, notes, bool(body.get("stream")), writer)
                else:
                    self.send_json(404, {"error": {"type": "not_found_error",
                                                   "message": f"no route POST {path[:80]}"}})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True

    return Handler


def wait_healthz(port: int, timeout_sec: float) -> int:
    """Exit status 0 once ``GET /healthz`` on 127.0.0.1:port answers 200, else 1."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=2) as response:
                if response.status == 200:
                    return 0
        except Exception:
            pass
        time.sleep(0.2)
    print(f"gemini_proxy: no answer on 127.0.0.1:{port}/healthz within {timeout_sec:g} s",
          file=sys.stderr)
    return 1


# -- the proxy's log, summed (the usage.json of a proxied run) --------------------------------


def summarize_log(path: str | os.PathLike[str]) -> dict[str, Any]:
    """Token totals of the generate requests in a ``--log`` file, plus what is odd in it."""
    totals = {"promptTokenCount": 0, "cachedContentTokenCount": 0, "candidatesTokenCount": 0,
              "thoughtsTokenCount": 0}
    summary: dict[str, Any] = {"exists": False, "n_generate": 0, "n_count_tokens": 0,
                               "statuses": {}, "n_ok_without_usage": 0, "n_cached_reported": 0,
                               "n_placeholder_signatures": 0, "n_client_disconnected": 0,
                               "dropped": [], "finish_reasons": {}, **totals}
    try:
        lines = open(path, encoding="utf-8", errors="replace").read().splitlines()
    except OSError:
        return summary
    summary["exists"] = True
    dropped: set[str] = set()
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict):
            continue
        status = str(record.get("upstream_status"))
        if record.get("kind") == "count_tokens":
            summary["n_count_tokens"] += 1
            continue
        summary["n_generate"] += 1
        summary["statuses"][status] = summary["statuses"].get(status, 0) + 1
        reason = str(record.get("finishReason"))
        summary["finish_reasons"][reason] = summary["finish_reasons"].get(reason, 0) + 1
        summary["n_placeholder_signatures"] += _count(record.get("placeholder_signatures")) or 0
        summary["n_client_disconnected"] += 1 if record.get("client_disconnected") else 0
        dropped.update(d for d in record.get("dropped") or [] if isinstance(d, str))
        if _count(record.get("cachedContentTokenCount")) is not None:
            summary["n_cached_reported"] += 1
        if record.get("upstream_status") == 200 and _count(record.get("promptTokenCount")) is None:
            summary["n_ok_without_usage"] += 1
        for name in totals:
            summary[name] += _count(record.get(name)) or 0
    summary["dropped"] = sorted(dropped)
    return summary


# -- command line ----------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--wait-healthz", action="store_true",
                        help="only wait until a proxy on --port answers /healthz")
    parser.add_argument("--timeout-sec", type=float, default=60.0, help="for --wait-healthz")
    parser.add_argument("--upstream-base", help="e.g. https://<gateway>/api/google")
    parser.add_argument("--model", help="upstream model id")
    parser.add_argument("--thinking-level", help="thinkingConfig.thinkingLevel")
    parser.add_argument("--max-output-tokens", type=int)
    parser.add_argument("--key-env", default=DEFAULT_KEY_ENV)
    parser.add_argument("--log", help="JSON lines, one per upstream request")
    parser.add_argument("--signature-file", help="JSON lines of thought signatures")
    parser.add_argument("--debug-dir")
    parser.add_argument("--debug-count", type=int, default=5)
    parser.add_argument("--keepalive-sec", type=float, default=15.0)
    parser.add_argument("--header-wait-sec", type=float, default=10.0)
    parser.add_argument("--upstream-timeout-sec", type=float, default=1800.0)
    args = parser.parse_args(argv)
    if args.wait_healthz:
        return wait_healthz(args.port, args.timeout_sec)
    missing = [name for name in ("upstream_base", "model", "thinking_level", "max_output_tokens")
               if not getattr(args, name)]
    if missing:
        parser.error("serving needs " + ", ".join("--" + m.replace("_", "-") for m in missing))
    key = os.environ.pop(args.key_env, "")
    if not key.strip():
        print(f"gemini_proxy: the variable {args.key_env} is unset or empty", file=sys.stderr)
        return 2
    settings = Settings(
        upstream_base=args.upstream_base, model=args.model, thinking_level=args.thinking_level,
        max_output_tokens=args.max_output_tokens, keepalive_sec=args.keepalive_sec,
        header_wait_sec=args.header_wait_sec, upstream_timeout_sec=args.upstream_timeout_sec,
        log_path=args.log, debug_dir=args.debug_dir, debug_count=args.debug_count)
    proxy = Proxy(settings, key, SignatureCache(args.signature_file))
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(proxy))
    server.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print(f"{now_iso()} gemini_proxy {VERSION} on 127.0.0.1:{args.port}: model {args.model}, "
          f"thinkingLevel {args.thinking_level}, maxOutputTokens {args.max_output_tokens}, "
          f"{len(proxy.cache)} cached signatures", file=sys.stderr, flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
