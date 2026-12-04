"""Tests for harness_adapters.common.thinking and the shipped thinking_map.yaml (D-15)."""

from __future__ import annotations

import typing
from pathlib import Path

import pytest
import yaml
from harbor.agents.installed.claude_code import ClaudeCodeOptions
from harbor.agents.installed.codex import CodexOptions
from harbor.agents.installed.pi import PiOptions
from penguin_agent.agent import PenguinOptions

from harness_adapters.common.meta import HARNESSES
from harness_adapters.common.thinking import (
    LEVELS,
    THINKING_MAP_FILE,
    ThinkingMapError,
    load_thinking_map,
    native,
)

# The parent agents' own options models, to check the table against the pinned code.
PARENT_OPTIONS = {
    "penguin": PenguinOptions,
    "claude_code": ClaudeCodeOptions,
    "codex": CodexOptions,
    "pi": PiOptions,
}


def test_confirmed_max_row() -> None:
    # D-15, confirmed 2026-11-28: max everywhere, except Pi, whose highest level is xhigh.
    assert native("penguin", "max") == {"thinking": "max"}
    assert native("claude_code", "max") == {"reasoning_effort": "max"}
    assert native("codex", "max") == {"reasoning_effort": "max"}
    assert native("pi", "max") == {"thinking": "xhigh"}


def test_table_covers_every_harness_and_level() -> None:
    table = load_thinking_map()
    assert set(table.harnesses) == set(HARNESSES)
    assert LEVELS == ("low", "medium", "high", "xhigh", "max")
    for entry in table.harnesses.values():
        assert list(entry.values) == list(LEVELS)
        assert entry.source.strip()


@pytest.mark.parametrize("harness", sorted(PARENT_OPTIONS))
def test_table_matches_the_parent_agents_options(harness) -> None:
    entry = load_thinking_map().harnesses[harness]
    field = PARENT_OPTIONS[harness].model_fields[entry.option]
    accepted = set(_literal_values(field.annotation))
    assert set(entry.native_values) == accepted
    for value in entry.values.values():
        if value is not None:
            # The parent model itself accepts the value under that option name.
            PARENT_OPTIONS[harness].model_validate({entry.option: value})


@pytest.mark.parametrize("harness, option", [
    ("penguin", "thinking"), ("claude_code", "reasoning_effort"),
    ("codex", "reasoning_effort"), ("pi", "thinking"), ("dsh", "reasoningEffort"),
])
def test_high_maps_directly(harness, option) -> None:
    assert native(harness, "high") == {option: "high"}


@pytest.mark.parametrize("level", ["low", "medium", "xhigh"])
@pytest.mark.parametrize("harness", HARNESSES)
def test_unconfirmed_levels_raise(harness, level) -> None:
    with pytest.raises(ThinkingMapError, match="no confirmed mapping"):
        native(harness, level)


def test_dsh_max_is_reasoning_effort_max() -> None:
    # DSH has no Harbor parent agent: the value goes into its llm-deepseek config (dsh.py).
    assert native("dsh", "max") == {"reasoningEffort": "max"}


def test_unknown_harness_and_level() -> None:
    with pytest.raises(ThinkingMapError, match="unknown harness"):
        native("claude", "max")
    with pytest.raises(ThinkingMapError, match="unknown thinking level"):
        native("pi", "ultra")


# -- checks on the table itself ---------------------------------------------------------------


def _shipped() -> dict:
    return yaml.safe_load(THINKING_MAP_FILE.read_text(encoding="utf-8"))


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "thinking_map_fixture.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _broken(tmp_path: Path, change) -> str:
    data = _shipped()
    change(data)
    with pytest.raises(ThinkingMapError) as info:
        load_thinking_map(_write(tmp_path, data))
    return str(info.value)


def test_value_outside_native_values(tmp_path) -> None:
    def change(d):
        d["harnesses"]["pi"]["values"]["max"] = "max"
    assert "not in native_values" in _broken(tmp_path, change)


def test_missing_level(tmp_path) -> None:
    def change(d):
        del d["harnesses"]["codex"]["values"]["low"]
    assert "must list the levels" in _broken(tmp_path, change)


def test_levels_must_match_the_option(tmp_path) -> None:
    def change(d):
        d["levels"] = ["low", "max"]
    assert "levels must be" in _broken(tmp_path, change)


def test_missing_harness(tmp_path) -> None:
    def change(d):
        del d["harnesses"]["dsh"]
    assert "harnesses must list exactly" in _broken(tmp_path, change)


def test_value_without_option(tmp_path) -> None:
    def change(d):
        d["harnesses"]["dsh"]["option"] = None
        d["harnesses"]["dsh"]["values"]["max"] = "max"
        d["harnesses"]["dsh"]["native_values"] = ["max"]
    assert "option is null" in _broken(tmp_path, change)


def test_unknown_field(tmp_path) -> None:
    def change(d):
        d["harnesses"]["pi"]["default"] = "high"
    assert "fields must be exactly" in _broken(tmp_path, change)


def test_empty_source(tmp_path) -> None:
    def change(d):
        d["harnesses"]["pi"]["source"] = " "
    assert "source must say" in _broken(tmp_path, change)


def test_schema_version(tmp_path) -> None:
    def change(d):
        d["schema_version"] = True
    assert "schema_version must be 1" in _broken(tmp_path, change)


def test_unquoted_off_is_caught(tmp_path) -> None:
    path = tmp_path / "thinking_map_fixture.yaml"
    text = THINKING_MAP_FILE.read_text(encoding="utf-8").replace('["off", ', "[off, ")
    assert "[off, " in text
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ThinkingMapError, match="quoted strings"):
        load_thinking_map(path)


def test_duplicate_key_is_refused(tmp_path) -> None:
    path = tmp_path / "thinking_map_fixture.yaml"
    text = THINKING_MAP_FILE.read_text(encoding="utf-8")
    path.write_text(text + "levels: []\n", encoding="utf-8")
    with pytest.raises(ThinkingMapError, match="DuplicateKeyError"):
        load_thinking_map(path)


def test_missing_file(tmp_path) -> None:
    with pytest.raises(ThinkingMapError, match="cannot read the file"):
        load_thinking_map(tmp_path / "missing_fixture.yaml")


def _literal_values(annotation) -> tuple:
    """Values of Literal[...], or of Literal[...] | None."""
    if typing.get_origin(annotation) is typing.Literal:
        return typing.get_args(annotation)
    values: list = []
    for arg in typing.get_args(annotation):
        if typing.get_origin(arg) is typing.Literal:
            values.extend(typing.get_args(arg))
    return tuple(values)
