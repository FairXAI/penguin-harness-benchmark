"""Model profiles for the harness adapters: read and check the host's ``models.yaml``.

``models.yaml`` lives on the host and is never committed; ``models.example.yaml`` next to
this package shows its shape with placeholders only::

    schema_version: 1
    price_table_version: "<date the prices were copied>"
    profiles:
      <profile name>:
        provider: <provider>
        model_id: "<model id from the provider's documentation>"
        openai_base_url: "<OpenAI-compatible URL, or null>"
        anthropic_base_url: "<Anthropic-compatible URL, or null>"
        api_key_env: <name of the host environment variable holding the key>
        price_usd_per_mtok: {input: <number>, cache_read: <number>, output: <number>}
        source: "<where the URLs and prices come from, and when they were read>"

A provider that bills writes to its prompt cache at their own rate adds ``cache_write`` to
``price_usd_per_mtok``. Every adapter prices tokens from this one table, so all harnesses
are charged the same way.

``google_base_url`` (optional) is the provider's Google generateContent URL (e.g. the
gateway's ``/api/google``). A profile may leave both ``openai_base_url`` and
``anthropic_base_url`` null when it sets this: Claude Code and Codex then reach the model
through the protocol proxy ``common/gemini_proxy.py`` (D-22).

``max_output_tokens`` (optional, an integer >= 1) is the largest output-token cap per model
call that the provider documents for the model; ``source`` says where it comes from. An
adapter run without ``--ak max_output_tokens`` uses it, so every harness asks for the same
cap (D-18, SPEC I9).

The file stores the name of the key's environment variable, never a key. Nothing here
returns a credential except `read_api_key`, whose result the caller must keep private.
Error messages name the file, profile and field, never a field's value or the value of an
environment variable. Checks that guard against a key pasted into the wrong place
(``api_key_env``, a URL, a field name) reject it without repeating it.
"""

from __future__ import annotations

import datetime
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from harness_adapters.common.scrub import secret_problem

SCHEMA_VERSION = 1

TOP_LEVEL_FIELDS = ("schema_version", "price_table_version", "profiles")
PROFILE_FIELDS = (
    "provider",
    "model_id",
    "openai_base_url",
    "anthropic_base_url",
    "api_key_env",
    "price_usd_per_mtok",
    "source",
)
OPTIONAL_PROFILE_FIELDS = ("max_output_tokens",)
# Only for a provider reached through common/gemini_proxy.py (D-22); not in models.example.yaml.
PROXY_PROFILE_FIELDS = ("google_base_url",)
REQUIRED_PRICE_FIELDS = ("input", "cache_read", "output")
OPTIONAL_PRICE_FIELDS = ("cache_write",)

# Profile names and unknown keys appear in error messages. The 24-character limits keep a
# key pasted into one of those places out of the messages: API keys are usually longer.
PROFILE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,23}$")
# Upper case only: a key pasted here instead of a variable name almost always has lower
# case letters, so it is refused and never reaches the "unset or empty" message.
ENV_NAME_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
# Unknown keys are named in errors only when they look like a field name.
FIELD_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,23}$")


class ModelsConfigError(ValueError):
    """A problem with models.yaml or a profile's key variable; never contains a credential."""


class DuplicateKeyError(yaml.constructor.ConstructorError):
    """The same key appears twice in one mapping (PyYAML would silently keep the last)."""


@dataclass(frozen=True)
class Prices:
    """USD per million tokens."""

    input: float
    cache_read: float
    output: float
    cache_write: float | None = None


@dataclass(frozen=True)
class ModelProfile:
    name: str
    provider: str
    model_id: str
    openai_base_url: str | None
    anthropic_base_url: str | None
    api_key_env: str
    prices: Prices
    source: str
    max_output_tokens: int | None = None
    google_base_url: str | None = None


@dataclass(frozen=True)
class ModelsFile:
    path: Path
    price_table_version: str
    profiles: dict[str, ModelProfile]

    def profile(self, name: str) -> ModelProfile:
        if name not in self.profiles:
            known = ", ".join(sorted(self.profiles))
            raise ModelsConfigError(
                f"{self.path}: no profile named {name!r} (profiles: {known})."
            )
        return self.profiles[name]


def load_models(path: str | Path) -> ModelsFile:
    """Read and check a models.yaml file; raise ModelsConfigError on any problem."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ModelsConfigError(f"{path}: cannot read the file ({exc.strerror}).") from None
    except UnicodeDecodeError as exc:
        raise ModelsConfigError(f"{path}: not valid UTF-8 (at byte {exc.start}).") from None
    try:
        data = yaml.load(text, Loader=_UniqueKeyLoader)
    except yaml.YAMLError as exc:
        # str(exc) quotes the offending line, which must not reach a log.
        raise ModelsConfigError(f"{path}: not valid YAML ({_yaml_error_place(exc)}).") from None

    where = str(path)
    _check_fields(where, data, TOP_LEVEL_FIELDS)
    version = data["schema_version"]
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        raise ModelsConfigError(
            f"{where}: schema_version must be {SCHEMA_VERSION}, got {_describe(version)}."
        )
    price_table_version = _text(f"{where}: price_table_version", data["price_table_version"])

    raw_profiles = data["profiles"]
    if not isinstance(raw_profiles, dict) or not raw_profiles:
        raise ModelsConfigError(f"{where}: profiles must be a non-empty mapping.")
    profiles: dict[str, ModelProfile] = {}
    for name, raw in raw_profiles.items():
        if not isinstance(name, str) or not PROFILE_NAME_PATTERN.fullmatch(name):
            raise ModelsConfigError(
                f"{where}: every profile name must match {PROFILE_NAME_PATTERN.pattern}."
            )
        profiles[name] = _profile(f"{where}: profile {name!r}", name, raw)
    return ModelsFile(path=path, price_table_version=price_table_version, profiles=profiles)


def read_api_key(profile: ModelProfile, environ: Mapping[str, str] | None = None) -> str:
    """Return the profile's API key from the host environment. Keep the result private.

    A value that `scrub.scrub_dir` could not remove from the logs (`scrub.secret_problem`) is
    refused here, before anything is spent, rather than when the logs are scrubbed.
    """
    env = os.environ if environ is None else environ
    value = env.get(profile.api_key_env)
    if value is None or not value.strip():
        raise ModelsConfigError(
            f"Profile {profile.name!r}: the host environment variable {profile.api_key_env} "
            "(its api_key_env) is unset or empty."
        )
    problem = secret_problem(value)
    if problem is not None:
        raise ModelsConfigError(
            f"Profile {profile.name!r}: the host environment variable {profile.api_key_env} "
            f"{problem}, so the log scrub could not remove it; export the key alone, "
            "without a trailing newline."
        )
    return value


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a mapping with the same key twice."""


def _construct_unique_mapping(
    loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            continue
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in seen
        except TypeError:
            continue  # construct_mapping reports the unhashable key itself
        if duplicate:
            raise DuplicateKeyError(None, None, "duplicate key", key_node.start_mark)
        seen.add(key)
    return loader.construct_mapping(node, deep=deep)


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


def _profile(where: str, name: str, raw: Any) -> ModelProfile:
    _check_fields(where, raw, PROFILE_FIELDS, OPTIONAL_PROFILE_FIELDS + PROXY_PROFILE_FIELDS)
    openai_base_url = _url(f"{where}: openai_base_url", raw["openai_base_url"])
    anthropic_base_url = _url(f"{where}: anthropic_base_url", raw["anthropic_base_url"])
    google_base_url = _url(f"{where}: google_base_url", raw.get("google_base_url"))
    if openai_base_url is None and anthropic_base_url is None and google_base_url is None:
        raise ModelsConfigError(
            f"{where}: set openai_base_url or anthropic_base_url (or google_base_url); "
            "both are null."
        )
    api_key_env = _text(f"{where}: api_key_env", raw["api_key_env"])
    if not ENV_NAME_PATTERN.fullmatch(api_key_env):
        raise ModelsConfigError(
            f"{where}: api_key_env must be an upper-case environment variable name such as "
            "DEEPSEEK_API_KEY (at most 64 characters). The file holds the variable's name, "
            "never the key itself."
        )
    return ModelProfile(
        name=name,
        provider=_text(f"{where}: provider", raw["provider"]),
        model_id=_text(f"{where}: model_id", raw["model_id"]),
        openai_base_url=openai_base_url,
        anthropic_base_url=anthropic_base_url,
        api_key_env=api_key_env,
        prices=_prices(f"{where}: price_usd_per_mtok", raw["price_usd_per_mtok"]),
        source=_text(f"{where}: source", raw["source"]),
        max_output_tokens=_token_cap(f"{where}: max_output_tokens", raw.get("max_output_tokens")),
        google_base_url=google_base_url,
    )


def _prices(where: str, raw: Any) -> Prices:
    _check_fields(where, raw, REQUIRED_PRICE_FIELDS, OPTIONAL_PRICE_FIELDS)
    cache_write = raw.get("cache_write")
    return Prices(
        input=_price(f"{where}.input", raw["input"]),
        cache_read=_price(f"{where}.cache_read", raw["cache_read"]),
        output=_price(f"{where}.output", raw["output"]),
        cache_write=None if cache_write is None else _price(f"{where}.cache_write", cache_write),
    )


def _check_fields(
    where: str,
    data: Any,
    required: tuple[str, ...],
    optional: tuple[str, ...] = (),
) -> None:
    if not isinstance(data, dict):
        raise ModelsConfigError(f"{where}: expected a mapping, got {_describe(data)}.")
    unknown = [key for key in data if key not in required + optional]
    if unknown:
        named = sorted(
            key for key in unknown if isinstance(key, str) and FIELD_NAME_PATTERN.fullmatch(key)
        )
        others = len(unknown) - len(named)
        parts = named + ([f"{others} other key(s) not shown"] if others else [])
        raise ModelsConfigError(
            f"{where}: unknown field(s) {', '.join(parts)}; "
            f"allowed: {', '.join(required + optional)}."
        )
    missing = [key for key in required if key not in data]
    if missing:
        raise ModelsConfigError(f"{where}: missing field(s) {', '.join(missing)}.")


def _text(where: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ModelsConfigError(f"{where}: expected a non-empty string, got {_describe(value)}.")
    if value.startswith("<") and value.endswith(">"):
        raise ModelsConfigError(
            f"{where}: still the placeholder from models.example.yaml; fill in the real value."
        )
    return value


def _url(where: str, value: Any) -> str | None:
    if value is None:
        return None
    value = _text(where, value)
    try:
        parts = urlsplit(value)
        # urlsplit strips surrounding whitespace itself, but the value is returned as written.
        ok = (
            not any(char.isspace() for char in value)
            and parts.scheme in ("http", "https")
            and bool(parts.hostname)
            and parts.username is None
            and parts.password is None
            and not parts.query
            and not parts.fragment
            and (parts.port is None or parts.port >= 1)  # .port raises on a bad port
        )
    except ValueError:
        ok = False
    if not ok:
        raise ModelsConfigError(
            f"{where}: expected null or an http(s) URL with a host, a valid port if any, "
            "no whitespace, and no user name, password, query or fragment."
        )
    return value


def _price(where: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        got = _describe(value)
    elif not math.isfinite(value):
        got = "a non-finite number"
    elif value < 0:
        got = "a negative number"
    else:
        return float(value)
    raise ModelsConfigError(
        f"{where}: expected a number >= 0 (USD per million tokens), got {got}."
    )


def _token_cap(where: str, value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        got = _describe(value)
    elif value < 1:
        got = "a number below 1"
    else:
        return value
    raise ModelsConfigError(f"{where}: expected an integer >= 1 (tokens), got {got}.")


def _describe(value: Any) -> str:
    """Name a value's kind without repeating the value."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, (datetime.date, datetime.datetime)):
        return "a YAML date (put the value in quotes)"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "an empty string" if not value.strip() else "a string"
    return f"a {type(value).__name__}"


def _yaml_error_place(exc: yaml.YAMLError) -> str:
    # Only the position and the error class: PyYAML's own wording can quote file content.
    mark = getattr(exc, "problem_mark", None)
    kind = type(exc).__name__
    if mark is None:
        return kind
    return f"{kind} at line {mark.line + 1}, column {mark.column + 1}"
