"""Tests for harness_adapters.common.options (the shared --ak options, SPEC 5.2).

Options are parsed through Harbor's own ``BaseAgent.parse_options`` on a fixture agent, so
the errors seen here are the ones ``harbor run`` prints.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from harbor.agents.base import BaseAgent
from harbor.agents.options import InstalledAgentOptions

from harness_adapters.common.meta import DEFAULT_TIME_BUDGET_NOTE
from harness_adapters.common.options import FrontierOptions

FIXTURE_MODELS = Path(__file__).parent / "fixtures" / "models_fixture.yaml"
# Stands in for a credential pasted into the wrong option.
FIXTURE_SECRET = "fixture-value-7f3a9c"

SHARED_OPTIONS = {
    "models_file",
    "model_profile",
    "thinking",
    "time_budget_note",
    "install_bundle",
    "harness_version",
    "max_output_tokens",
    "skill_dir",
    "inject_dir",
    "agent_state_tar",
    "host_penguin_home",
    "host_project_id",
}
REQUIRED_OPTIONS = {"models_file", "model_profile", "install_bundle", "harness_version"}


class OptionsFixtureAgent(BaseAgent):
    options_model = FrontierOptions

    @staticmethod
    def name() -> str:
        return "options-fixture"

    def version(self) -> str:
        return "0"

    async def setup(self, environment) -> None:
        raise NotImplementedError

    async def run(self, instruction, environment, context) -> None:
        raise NotImplementedError


@pytest.fixture
def host(tmp_path: Path) -> dict[str, Path]:
    bundle = tmp_path / "bundle-fixture.tar"
    bundle.write_bytes(b"fixture")
    skill = tmp_path / "skill-fixture"
    skill.mkdir()
    (skill / "SKILL.md").write_text("fixture\n", encoding="utf-8")
    inject = tmp_path / "inject-fixture"
    inject.mkdir()
    state = tmp_path / "state-fixture.tar.gz"
    state.write_bytes(b"fixture")
    return {"bundle": bundle, "skill": skill, "inject": inject, "state": state}


def _kwargs(host: dict[str, Path], **override) -> dict:
    kwargs = {
        "models_file": str(FIXTURE_MODELS),
        "model_profile": "fixture-openai",
        "install_bundle": str(host["bundle"]),
        "harness_version": "2.1.3",
    }
    kwargs.update(override)
    return kwargs


def _parse(kwargs: dict) -> FrontierOptions:
    return OptionsFixtureAgent.parse_options(kwargs)


def _error(kwargs: dict) -> str:
    with pytest.raises(ValueError) as info:
        _parse(kwargs)
    return str(info.value)


def test_required_options_and_defaults(host) -> None:
    options = _parse(_kwargs(host))
    assert options.thinking == "high"
    assert options.time_budget_note == DEFAULT_TIME_BUDGET_NOTE
    assert options.max_output_tokens is None
    for name in ("skill_dir", "inject_dir", "agent_state_tar", "host_penguin_home",
                 "host_project_id"):
        assert getattr(options, name) is None
    assert options.profile.model_id == "fixture-model-a"
    assert options.models.price_table_version == "fixture-2000-01-01"
    assert options.install_bundle == str(host["bundle"])


def test_every_option_given(host) -> None:
    options = _parse(_kwargs(
        host,
        model_profile="fixture.anthropic_2",
        thinking="high",
        time_budget_note="About {minutes} min.",
        max_output_tokens=32000,
        skill_dir=str(host["skill"]),
        inject_dir=str(host["inject"]),
        agent_state_tar=str(host["state"]),
        host_penguin_home="/somewhere/penguin",
        host_project_id="default_project",
    ))
    assert options.profile.model_id == "fixture-model-b"
    assert options.max_output_tokens == 32000
    assert options.skill_dir == str(host["skill"])
    assert options.agent_state_tar == str(host["state"])


def test_schema_lists_every_shared_option() -> None:
    schema = OptionsFixtureAgent.options_schema()
    assert set(schema["properties"]) == SHARED_OPTIONS
    assert set(schema["required"]) == REQUIRED_OPTIONS
    assert schema["additionalProperties"] is False


def test_missing_required_options_are_named() -> None:
    message = _error({})
    for name in REQUIRED_OPTIONS:
        assert f"{name}: Field required" in message


def test_unknown_option_is_refused(host) -> None:
    assert "Unknown option 'max_turns'." in _error(_kwargs(host, max_turns=5))


@pytest.mark.parametrize(
    ("option", "value", "expected"),
    [
        ("models_file", "missing.yaml", "must be an existing file"),
        ("install_bundle", "missing.tar", "must be an existing file"),
        ("install_bundle", "skill", "must be an existing file"),
        ("agent_state_tar", "missing.tar.gz", "must be an existing file"),
        ("skill_dir", "missing", "must be an existing directory"),
        ("skill_dir", "bundle", "must be an existing directory"),
        ("inject_dir", "missing", "must be an existing directory"),
        ("install_bundle", "   ", "must be a non-empty path"),
    ],
)
def test_paths_must_exist_and_have_the_right_kind(host, option, value, expected) -> None:
    if value in host:
        value = str(host[value])
    elif value.strip():
        value = str(host["bundle"].parent / value)
    assert f"{option}: Value error, {expected}" in _error(_kwargs(host, **{option: value}))


def test_relative_and_home_paths_become_absolute(host, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(host["bundle"].parent))
    monkeypatch.chdir(host["bundle"].parent)
    options = _parse(_kwargs(host, install_bundle="~/bundle-fixture.tar",
                             skill_dir="skill-fixture"))
    assert options.install_bundle == str(host["bundle"])
    assert options.skill_dir == str(host["skill"])


def test_unknown_profile_names_the_known_ones(host) -> None:
    message = _error(_kwargs(host, model_profile="nope"))
    assert "no profile named 'nope'" in message
    assert "fixture-openai" in message


def test_profile_name_that_cannot_be_a_profile_is_not_repeated(host) -> None:
    message = _error(_kwargs(host, model_profile=FIXTURE_SECRET * 2))
    assert "model_profile: Value error, must match" in message
    assert FIXTURE_SECRET not in message


def test_bad_models_file_is_reported(host, tmp_path) -> None:
    broken = tmp_path / "models-fixture.yaml"
    broken.write_text("schema_version: [\n", encoding="utf-8")
    assert "not valid YAML" in _error(_kwargs(host, models_file=str(broken)))


@pytest.mark.parametrize("version", ["2.1.3", "0.2.13", "10.0.0", "1.0.0-beta.1", "1.2.3+build.5"])
def test_exact_versions_are_accepted(host, version) -> None:
    assert _parse(_kwargs(host, harness_version=version)).harness_version == version


@pytest.mark.parametrize(
    "version", ["latest", "^2.1.3", "~2.1.3", "2.1", "v2.1.3", "2.1.3 ", "01.2.3", "2.1.x", ""]
)
def test_inexact_versions_are_refused(host, version) -> None:
    assert "harness_version: Value error, must be an exact version" in _error(
        _kwargs(host, harness_version=version)
    )


@pytest.mark.parametrize("level", ["low", "medium", "high", "xhigh", "max"])
def test_unified_thinking_levels(host, level) -> None:
    assert _parse(_kwargs(host, thinking=level)).thinking == level


@pytest.mark.parametrize("level", ["ultra", "MAX", "off", "none"])
def test_other_thinking_levels_are_refused(host, level) -> None:
    assert "thinking:" in _error(_kwargs(host, thinking=level))


@pytest.mark.parametrize(
    "note", ["You have {minutes} minutes.", "No placeholder at all.", "{{braces}} and {minutes}"]
)
def test_time_budget_note_accepted(host, note) -> None:
    assert _parse(_kwargs(host, time_budget_note=note)).time_budget_note == note


@pytest.mark.parametrize("note", ["{min} minutes", "{minutes:d} minutes", "{0}", "{", "}", "", "  "])
def test_time_budget_note_refused(host, note) -> None:
    assert "time_budget_note:" in _error(_kwargs(host, time_budget_note=note))


@pytest.mark.parametrize("value", [0, -1, "many"])
def test_max_output_tokens_must_be_positive(host, value) -> None:
    assert "max_output_tokens:" in _error(_kwargs(host, max_output_tokens=value))


def test_rsi_inserted_options_are_accepted(host) -> None:
    # Harbor's --ak parser turns 123 into an int; AgentOptions coerces it back to a string.
    options = _parse(_kwargs(host, host_penguin_home="/x/penguin", host_project_id=123))
    assert options.host_project_id == "123"


def test_error_messages_never_repeat_option_values(host) -> None:
    # model_profile: test_profile_name_that_cannot_be_a_profile_is_not_repeated.
    for option in ("models_file", "install_bundle", "agent_state_tar", "skill_dir",
                   "inject_dir", "harness_version", "time_budget_note", "thinking",
                   "max_output_tokens"):
        value = FIXTURE_SECRET + ("{" if option == "time_budget_note" else "")
        message = _error(_kwargs(host, **{option: value}))
        assert FIXTURE_SECRET not in message, option


def test_preflight_checks_the_host_before_any_trial(host) -> None:
    with pytest.raises(ValueError, match="install_bundle: Value error"):
        OptionsFixtureAgent.preflight(_kwargs(host, install_bundle="/no/such/bundle.tar"))


def test_combines_with_an_installed_agent_options_model(host) -> None:
    class CombinedOptions(FrontierOptions, InstalledAgentOptions):
        pass

    options = CombinedOptions.model_validate(_kwargs(host, prompt_template_path="t.j2"))
    assert options.prompt_template_path == "t.j2"
    assert options.profile.model_id == "fixture-model-a"
    assert set(CombinedOptions.model_fields) == SHARED_OPTIONS | set(
        InstalledAgentOptions.model_fields
    )
    with pytest.raises(ValueError, match="extra_forbidden|Extra inputs"):
        CombinedOptions.model_validate(_kwargs(host, max_turns=5))
