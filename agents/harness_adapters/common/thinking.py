"""Translate the unified thinking level into each harness's native option (D-15, SPEC 4 I6).

The table is ``thinking_map.yaml`` next to this file::

    native("pi", "max") == {"thinking": "xhigh"}

The returned mapping is the ``--ak`` option and value an adapter passes to its parent agent,
and what it records as ``thinking_native`` in harness_meta.json. The table must list every
unified level (the ``thinking`` option's values, `options.ThinkingLevel`) for every harness
(`meta.HARNESSES`). A level left null for a harness is not confirmed yet: asking for it
raises ThinkingMapError at run time, never a silent default.
"""

from __future__ import annotations

import typing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from harness_adapters.common.meta import HARNESSES
# models.py's SafeLoader that refuses a key repeated in one mapping.
from harness_adapters.common.models import _UniqueKeyLoader
from harness_adapters.common.options import ThinkingLevel

THINKING_MAP_FILE = Path(__file__).with_name("thinking_map.yaml")
MAP_SCHEMA_VERSION = 1
LEVELS = typing.get_args(ThinkingLevel)
TOP_LEVEL_FIELDS = ("schema_version", "levels", "harnesses")
HARNESS_FIELDS = ("option", "native_values", "values", "source")


class ThinkingMapError(ValueError):
    """A problem with thinking_map.yaml, or a level it does not map for a harness."""


@dataclass(frozen=True)
class HarnessThinking:
    option: str | None
    native_values: tuple[str, ...]
    values: dict[str, str | None]
    source: str


@dataclass(frozen=True)
class ThinkingMap:
    path: Path
    harnesses: dict[str, HarnessThinking]

    def native(self, harness: str, level: str) -> dict[str, str]:
        """``{option: value}`` for ``level`` on ``harness``; raise if it is not confirmed."""
        if harness not in self.harnesses:
            raise ThinkingMapError(f"unknown harness; harnesses: {', '.join(self.harnesses)}")
        if level not in LEVELS:
            raise ThinkingMapError(f"unknown thinking level; levels: {', '.join(LEVELS)}")
        entry = self.harnesses[harness]
        value = entry.values[level]
        if value is None:
            raise ThinkingMapError(
                f"{self.path}: thinking level {level!r} has no confirmed mapping for {harness} "
                f"(null in the table; D-15). Confirm one, with its source, before using it."
            )
        return {entry.option: value}


def load_thinking_map(path: str | Path = THINKING_MAP_FILE) -> ThinkingMap:
    """Read and check the table; raise ThinkingMapError on any problem."""
    path = Path(path)
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    except OSError as exc:
        raise ThinkingMapError(f"{path}: cannot read the file ({exc.strerror}).") from None
    except UnicodeDecodeError as exc:
        raise ThinkingMapError(f"{path}: not valid UTF-8 (at byte {exc.start}).") from None
    except yaml.YAMLError as exc:
        raise ThinkingMapError(f"{path}: not valid YAML ({type(exc).__name__}).") from None
    _fields(str(path), data, TOP_LEVEL_FIELDS)
    if data["schema_version"] != MAP_SCHEMA_VERSION or isinstance(data["schema_version"], bool):
        raise ThinkingMapError(f"{path}: schema_version must be {MAP_SCHEMA_VERSION}.")
    if data["levels"] != list(LEVELS):
        raise ThinkingMapError(
            f"{path}: levels must be {list(LEVELS)}, the values of the thinking option."
        )
    raw = data["harnesses"]
    if not isinstance(raw, dict) or set(raw) != set(HARNESSES):
        raise ThinkingMapError(f"{path}: harnesses must list exactly {', '.join(HARNESSES)}.")
    harnesses = {name: _harness(f"{path}: {name}", raw[name]) for name in HARNESSES}
    return ThinkingMap(path=path, harnesses=harnesses)


def native(harness: str, level: str, path: str | Path = THINKING_MAP_FILE) -> dict[str, str]:
    """``load_thinking_map(path).native(harness, level)``."""
    return load_thinking_map(path).native(harness, level)


def _harness(where: str, raw: Any) -> HarnessThinking:
    _fields(where, raw, HARNESS_FIELDS)
    option, native_values, values, source = (raw[name] for name in HARNESS_FIELDS)
    if option is not None and not _is_name(option):
        raise ThinkingMapError(f"{where}: option must be an option name or null.")
    if not isinstance(native_values, list) or not all(_is_name(v) for v in native_values):
        raise ThinkingMapError(
            f"{where}: native_values must be a list of quoted strings "
            "(unquoted, YAML reads off/on/yes/no as booleans)."
        )
    if not isinstance(values, dict) or list(values) != list(LEVELS):
        raise ThinkingMapError(f"{where}: values must list the levels {list(LEVELS)} in order.")
    for level, value in values.items():
        if value is None:
            continue
        if option is None:
            raise ThinkingMapError(f"{where}: {level} has a value but option is null.")
        if value not in native_values:
            raise ThinkingMapError(f"{where}: the value for {level} is not in native_values.")
    if not isinstance(source, str) or not source.strip():
        raise ThinkingMapError(f"{where}: source must say where the option and values come from.")
    return HarnessThinking(
        option=option, native_values=tuple(native_values), values=dict(values), source=source
    )


def _fields(where: str, data: Any, fields: tuple[str, ...]) -> None:
    if not isinstance(data, dict):
        raise ThinkingMapError(f"{where}: expected a mapping.")
    if set(data) != set(fields):
        raise ThinkingMapError(f"{where}: fields must be exactly {', '.join(fields)}.")


def _is_name(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())
