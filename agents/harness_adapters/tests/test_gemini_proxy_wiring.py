"""How the adapters use the gemini proxy: the profile field, the protocol record, the run
command and usage from the proxy's log (D-22)."""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest

from harness_adapters.common.meta import PROXIED_PROTOCOL, build_meta, proxied_protocol
from harness_adapters.common.models import ModelsConfigError, load_models
from harness_adapters.common.runtime import (
    GEMINI_PROXY_FILE,
    GEMINI_PROXY_PLACEHOLDER_KEY,
    FrontierInstalled,
    sha256_file,
)

PROFILES = """\
schema_version: 1
price_table_version: "fixture-2000-01-01"
profiles:
  fixture-google:
    provider: fixture-provider
    model_id: "fixture-gemini"
    openai_base_url: null
    anthropic_base_url: null
    google_base_url: "https://fixture.invalid/api/google"
    api_key_env: FIXTURE_API_KEY
    price_usd_per_mtok: {input: 10, cache_read: 1, output: 100}
    source: "fixture: not real prices"
    max_output_tokens: 1000
"""


def _models(tmp_path: Path, text: str = PROFILES):
    path = tmp_path / "models_fixture.yaml"
    path.write_text(text)
    return load_models(path)


def test_a_google_only_profile_is_valid(tmp_path: Path) -> None:
    profile = _models(tmp_path).profile("fixture-google")
    assert profile.google_base_url == "https://fixture.invalid/api/google"
    assert profile.openai_base_url is None and profile.anthropic_base_url is None
    with pytest.raises(ModelsConfigError, match="both are null"):
        _models(tmp_path, PROFILES.replace('    google_base_url: "https://fixture.invalid/api/google"\n', ""))


def test_proxied_protocol_and_its_host(tmp_path: Path) -> None:
    sha = sha256_file(GEMINI_PROXY_FILE)
    protocol = proxied_protocol("openai-responses", sha)
    assert protocol == f"openai-responses via gemini-proxy {sha[:12]} to google-generatecontent"
    assert PROXIED_PROTOCOL.fullmatch(protocol)
    meta = build_meta(
        harness="codex", harness_version="0.172.0", install_bundle_sha256="0" * 64,
        adapter_git_commit=None, profile=_models(tmp_path).profile("fixture-google"),
        protocol=protocol, thinking_level="max",
        thinking_native={"reasoning_effort": "max", "gemini_thinking_level": "max"},
        max_output_tokens=1000, run_timeout_sec=600, instruction="x", time_budget_note="n",
        auto_approve=True, tools_disabled=["web_search"], mcp_servers=[])
    assert meta["base_url_host"] == "fixture.invalid" and meta["protocol"] == protocol
    with pytest.raises(ValueError):
        proxied_protocol("openai-chat", sha)


class _Stub(FrontierInstalled):
    HARNESS = "codex"
    VERSION_COMMAND = "codex"


def _stub(tmp_path: Path) -> _Stub:
    stub = _Stub()
    stub.options = SimpleNamespace(profile=_models(tmp_path).profile("fixture-google"), thinking="max")
    stub.logs_dir = tmp_path
    stub.environment_logs_dir = PurePosixPath("/logs/agent")
    stub._max_output_tokens = 1000
    return stub


def test_proxy_start_command(tmp_path: Path) -> None:
    stub = _stub(tmp_path)
    assert stub.uses_gemini_proxy(None) and not stub.uses_gemini_proxy("https://x.invalid/v1")
    command = stub.proxy_start("/run/fcs-run/gemini_proxy.py", "/run/fcs-secrets/api_key", "OPENAI_API_KEY")
    # the key file is read into the proxy's environment only and deleted after /healthz answers
    assert command.startswith('GEMINI_PROXY_API_KEY="$(cat /run/fcs-secrets/api_key)" python3 -I ')
    assert command.index("--wait-healthz") < command.index("rm -f /run/fcs-secrets/api_key")
    assert command.endswith(f"export OPENAI_API_KEY={GEMINI_PROXY_PLACEHOLDER_KEY} && ")
    for part in ("--model fixture-gemini", "--thinking-level max", "--max-output-tokens 1000",
                 "--upstream-base https://fixture.invalid/api/google", "--log /logs/agent/gemini-proxy.jsonl"):
        assert part in command
    stub.options.thinking = "high"
    assert "--thinking-level high" in stub.proxy_start("p", "k", "V")
    stub.options.thinking = "low"
    with pytest.raises(ValueError, match="mapped levels: high, max"):
        stub.proxy_start("p", "k", "V")


def test_proxy_usage_comes_from_the_log(tmp_path: Path) -> None:
    rows = [{"kind": "generate", "upstream_status": 200, "promptTokenCount": 100,
             "cachedContentTokenCount": None, "candidatesTokenCount": 10, "thoughtsTokenCount": 5},
            {"kind": "generate", "upstream_status": 429}]
    (tmp_path / "gemini-proxy.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    usage = _stub(tmp_path).proxy_usage({"n_input_tokens": 100, "n_cache_read_tokens": 0,
                                          "n_output_tokens": 10, "harness_reported_cost_usd": 0.5,
                                          "warnings": ["w"]})
    assert (usage["n_input_tokens"], usage["n_cache_read_tokens"], usage["n_output_tokens"],
            usage["n_reasoning_tokens"], usage["n_requests"]) == (100, 0, 15, 5, 2)
    assert usage["harness_reported_cost_usd"] == 0.5
    text = " | ".join(usage["warnings"])
    assert "harness's own log: w" in text and "{'429': 1}" in text
    assert "n_output_tokens: the harness's own count is 10, the proxy log's 15" in text
    (tmp_path / "none").mkdir()
    missing = _stub(tmp_path / "none").proxy_usage({"warnings": []})
    assert missing["n_input_tokens"] is None and "no gemini-proxy.jsonl" in missing["warnings"][0]


def _proxied(cls, tmp_path: Path, thinking_native: dict):
    agent = object.__new__(cls)
    agent.options = SimpleNamespace(profile=_models(tmp_path).profile("fixture-google"), thinking="max")
    agent._thinking_native = thinking_native
    agent._max_output_tokens = 1000
    return agent


@pytest.mark.parametrize("level", ["high", "max"])
def test_pi_and_dsh_point_their_client_at_the_proxy(tmp_path: Path, level: str) -> None:
    import yaml

    from harness_adapters.common.runtime import GEMINI_PROXY_URL
    from harness_adapters.dsh import FrontierDSH
    from harness_adapters.pi import FrontierPi

    pi_level = "xhigh" if level == "max" else "high"
    pi = _proxied(FrontierPi, tmp_path, {"thinking": pi_level})
    pi.options.thinking = level
    assert pi.via_proxy
    provider = json.loads(pi.models_json())["providers"]["fcs"]
    assert provider["baseUrl"] == GEMINI_PROXY_URL + "/v1" and provider["api"] == "openai-responses"
    assert provider["models"][0]["thinkingLevelMap"] == {pi_level: level}
    assert pi.gemini_thinking_level() == level
    dsh = _proxied(FrontierDSH, tmp_path, {"reasoningEffort": level})
    dsh.options.thinking = level
    assert dsh.via_proxy
    route = yaml.safe_load(dsh.patch_yaml())[0]
    assert route["id"] == "llm-deepseek" and route["config"]["baseURL"] == GEMINI_PROXY_URL
    assert route["config"]["reasoningEffort"] == level
    assert dsh.gemini_thinking_level() == level
