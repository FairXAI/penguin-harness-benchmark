"""Tests for harness_adapters.common.models (models.yaml loading and key lookup)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from harness_adapters.common.models import (
    OPTIONAL_PROFILE_FIELDS,
    PROFILE_FIELDS,
    REQUIRED_PRICE_FIELDS,
    TOP_LEVEL_FIELDS,
    ModelsConfigError,
    Prices,
    load_models,
    read_api_key,
)

FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE_FILE = FIXTURES / "models_fixture.yaml"
EXAMPLE_FILE = Path(__file__).parents[1] / "models.example.yaml"
# Stands in for a credential; short enough that the repository's secret scanner ignores it.
FIXTURE_SECRET = "fixture-value-7f3a9c"


def _write(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _valid_data() -> dict:
    return yaml.safe_load(FIXTURE_FILE.read_text(encoding="utf-8"))


def _first_profile(data: dict) -> dict:
    return data["profiles"]["fixture-openai"]


def test_fixture_file_loads() -> None:
    models = load_models(FIXTURE_FILE)
    assert models.price_table_version == "fixture-2000-01-01"
    assert sorted(models.profiles) == ["fixture-openai", "fixture.anthropic_2"]

    a = models.profile("fixture-openai")
    assert a.name == "fixture-openai"
    assert a.provider == "fixture-provider"
    assert a.model_id == "fixture-model-a"
    assert a.openai_base_url == "https://fixture.invalid/openai/v1"
    assert a.anthropic_base_url is None
    assert a.api_key_env == "FIXTURE_API_KEY"
    assert a.prices == Prices(input=10.0, cache_read=1.0, output=100.0, cache_write=None)
    assert a.source == "fixture: not real prices"

    b = models.profile("fixture.anthropic_2")
    assert b.openai_base_url is None
    assert b.anthropic_base_url == "https://fixture.invalid/anthropic"
    # Integer prices in YAML become floats.
    assert b.prices == Prices(input=20.0, cache_read=2.0, output=200.0, cache_write=25.0)
    assert all(
        isinstance(value, float)
        for value in (b.prices.input, b.prices.cache_read, b.prices.output, b.prices.cache_write)
    )


def test_unknown_profile_lists_known_ones() -> None:
    models = load_models(FIXTURE_FILE)
    with pytest.raises(ModelsConfigError) as err:
        models.profile("no-such-profile")
    message = str(err.value)
    assert "no-such-profile" in message
    assert "fixture-openai" in message and "fixture.anthropic_2" in message


def test_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ModelsConfigError, match="cannot read the file"):
        load_models(tmp_path / "absent.yaml")


def test_invalid_yaml_does_not_quote_the_line(tmp_path: Path) -> None:
    path = tmp_path / "models.yaml"
    path.write_text(
        f"schema_version: 1\nprofiles: [unclosed {FIXTURE_SECRET}\n", encoding="utf-8"
    )
    with pytest.raises(ModelsConfigError) as err:
        load_models(path)
    message = str(err.value)
    assert "not valid YAML" in message and "line" in message
    assert FIXTURE_SECRET not in message


@pytest.mark.parametrize("content", ["", "just a string\n", "- a\n- list\n"])
def test_top_level_must_be_a_mapping(tmp_path: Path, content: str) -> None:
    path = tmp_path / "models.yaml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ModelsConfigError, match="expected a mapping"):
        load_models(path)


def test_wrong_schema_version(tmp_path: Path) -> None:
    data = _valid_data()
    data["schema_version"] = 2
    with pytest.raises(ModelsConfigError, match="schema_version must be 1"):
        load_models(_write(tmp_path, data))


def test_schema_version_true_is_not_1(tmp_path: Path) -> None:
    # True == 1 in Python; a boolean must still be rejected.
    data = _valid_data()
    data["schema_version"] = True
    with pytest.raises(ModelsConfigError, match="schema_version must be 1"):
        load_models(_write(tmp_path, data))


def test_unquoted_date_is_rejected_with_a_hint(tmp_path: Path) -> None:
    path = tmp_path / "models.yaml"
    text = FIXTURE_FILE.read_text(encoding="utf-8").replace(
        'price_table_version: "fixture-2000-01-01"', "price_table_version: 2000-01-01"
    )
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ModelsConfigError, match="quotes"):
        load_models(path)


def test_unknown_top_level_field(tmp_path: Path) -> None:
    data = _valid_data()
    data["extra"] = 1
    with pytest.raises(ModelsConfigError, match="unknown field"):
        load_models(_write(tmp_path, data))


@pytest.mark.parametrize("field", TOP_LEVEL_FIELDS)
def test_missing_top_level_field(tmp_path: Path, field: str) -> None:
    data = _valid_data()
    del data[field]
    with pytest.raises(ModelsConfigError, match=f"missing field.*{field}"):
        load_models(_write(tmp_path, data))


def test_empty_profiles(tmp_path: Path) -> None:
    data = _valid_data()
    data["profiles"] = {}
    with pytest.raises(ModelsConfigError, match="non-empty mapping"):
        load_models(_write(tmp_path, data))


@pytest.mark.parametrize(
    "name",
    [
        "has space",
        "-leading-dash",
        "x" * 25,
        FIXTURE_SECRET + "!",
        "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",  # 32 hex digits, the shape of some keys
    ],
)
def test_bad_profile_name_is_not_repeated(tmp_path: Path, name: str) -> None:
    data = _valid_data()
    data["profiles"][name] = data["profiles"].pop("fixture-openai")
    with pytest.raises(ModelsConfigError) as err:
        load_models(_write(tmp_path, data))
    message = str(err.value)
    assert "every profile name must match" in message
    assert name not in message


def test_profile_name_of_24_characters_is_accepted(tmp_path: Path) -> None:
    data = _valid_data()
    name = "x" * 24
    data["profiles"][name] = data["profiles"].pop("fixture-openai")
    assert load_models(_write(tmp_path, data)).profile(name).model_id == "fixture-model-a"


@pytest.mark.parametrize("field", PROFILE_FIELDS)
def test_missing_profile_field(tmp_path: Path, field: str) -> None:
    data = _valid_data()
    del _first_profile(data)[field]
    with pytest.raises(ModelsConfigError) as err:
        load_models(_write(tmp_path, data))
    message = str(err.value)
    assert "missing field" in message and field in message
    assert "fixture-openai" in message


def test_key_written_into_the_file_is_rejected_without_echo(tmp_path: Path) -> None:
    data = _valid_data()
    _first_profile(data)["api_key"] = FIXTURE_SECRET
    with pytest.raises(ModelsConfigError) as err:
        load_models(_write(tmp_path, data))
    message = str(err.value)
    assert "unknown field(s) api_key" in message
    assert FIXTURE_SECRET not in message


@pytest.mark.parametrize(
    "key",
    [
        FIXTURE_SECRET,  # has dashes
        "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6",  # 32 lower-case hex digits, starts with a letter
        "x" * 25,  # longer than any field name
    ],
)
def test_unknown_key_that_is_not_field_like_is_counted_not_named(
    tmp_path: Path, key: str
) -> None:
    data = _valid_data()
    _first_profile(data)["price_usd_per_mtok"][key] = 1
    with pytest.raises(ModelsConfigError) as err:
        load_models(_write(tmp_path, data))
    message = str(err.value)
    assert "unknown field(s) 1 other key(s) not shown" in message
    assert key not in message


@pytest.mark.parametrize(
    "value",
    [
        FIXTURE_SECRET,  # has dashes
        "FixtureValue7f3a9cQ2",  # letters and digits, mixed case
        "7f3a9c0b1d2e4f5a6b7c",  # lower-case hex
        "fixture_api_key",  # a variable name, but not upper case
        "A" * 65,  # too long
        "1FIXTURE",  # starts with a digit
    ],
)
def test_api_key_env_must_be_an_upper_case_variable_name(tmp_path: Path, value: str) -> None:
    data = _valid_data()
    _first_profile(data)["api_key_env"] = value
    with pytest.raises(ModelsConfigError) as err:
        load_models(_write(tmp_path, data))
    message = str(err.value)
    assert "upper-case environment variable name" in message
    assert value not in message


@pytest.mark.parametrize("value", ["X", "FIXTURE_API_KEY", "A" + "_" * 63])
def test_api_key_env_accepts_variable_names(tmp_path: Path, value: str) -> None:
    data = _valid_data()
    _first_profile(data)["api_key_env"] = value
    assert load_models(_write(tmp_path, data)).profile("fixture-openai").api_key_env == value


@pytest.mark.parametrize("field", ["provider", "model_id", "source", "api_key_env"])
@pytest.mark.parametrize("value", ["", "   ", None, 5, ["a"]])
def test_text_fields_must_be_non_empty_strings(tmp_path: Path, field: str, value) -> None:
    data = _valid_data()
    _first_profile(data)[field] = value
    with pytest.raises(ModelsConfigError, match=f"{field}: expected a non-empty string"):
        load_models(_write(tmp_path, data))


def test_both_urls_null(tmp_path: Path) -> None:
    data = _valid_data()
    _first_profile(data)["openai_base_url"] = None
    with pytest.raises(ModelsConfigError, match="both are null"):
        load_models(_write(tmp_path, data))


@pytest.mark.parametrize(
    "value",
    [
        "ftp://fixture.invalid",
        "fixture.invalid/v1",
        "https://",
        "https:///v1",
        f"https://user:{FIXTURE_SECRET}@fixture.invalid/v1",
        f"https://{FIXTURE_SECRET}@fixture.invalid/v1",
        f"https://fixture.invalid/v1?key={FIXTURE_SECRET}",
        f"https://fixture.invalid/v1#{FIXTURE_SECRET}",
        "https://[::1/v1",  # urlsplit raises ValueError
        " https://fixture.invalid/v1",  # urlsplit would strip the space
        "https://fixture.invalid/v1\n",
        "https://fix ture.invalid/v1",
        "https://fixture.invalid:abc/v1",  # .port raises ValueError
        "https://fixture.invalid:99999/v1",
        "https://fixture.invalid:0/v1",
    ],
)
def test_url_must_be_plain_http(tmp_path: Path, value: str) -> None:
    data = _valid_data()
    _first_profile(data)["openai_base_url"] = value
    with pytest.raises(ModelsConfigError) as err:
        load_models(_write(tmp_path, data))
    message = str(err.value)
    assert "openai_base_url: expected null or an http(s) URL" in message
    assert FIXTURE_SECRET not in message
    assert "fixture.invalid" not in message.replace(str(tmp_path), "")


@pytest.mark.parametrize(
    "value", ["http://127.0.0.1:8080/v1", "https://fixture.invalid", "https://fixture.invalid/a/b"]
)
def test_url_accepts_plain_http(tmp_path: Path, value: str) -> None:
    data = _valid_data()
    _first_profile(data)["openai_base_url"] = value
    assert load_models(_write(tmp_path, data)).profile("fixture-openai").openai_base_url == value


@pytest.mark.parametrize(
    "text",
    [
        # The same profile twice.
        "schema_version: 1\nprice_table_version: v\nprofiles:\n  p: {}\n  p: {}\n",
        # The same price twice.
        "schema_version: 1\nprice_table_version: v\nprofiles:\n  p:\n"
        "    price_usd_per_mtok: {input: 1, input: 2}\n",
        # The same top-level field twice.
        "schema_version: 1\nschema_version: 1\n",
        # A key-like key twice: rejected, and not repeated in the message.
        f"schema_version: 1\n{FIXTURE_SECRET}: 1\n{FIXTURE_SECRET}: 2\n",
    ],
)
def test_duplicate_keys_are_rejected(tmp_path: Path, text: str) -> None:
    path = tmp_path / "models.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ModelsConfigError, match="DuplicateKeyError at line") as err:
        load_models(path)
    assert FIXTURE_SECRET not in str(err.value)


def test_yaml_merge_keys_are_not_duplicates(tmp_path: Path) -> None:
    # "<<: *base" copies a profile and model_id then overrides one field: not a duplicate.
    text = FIXTURE_FILE.read_text(encoding="utf-8").replace(
        "  fixture-openai:\n", "  fixture-openai: &base\n"
    )
    text += '  fixture-merged:\n    <<: *base\n    model_id: "fixture-model-c"\n'
    path = tmp_path / "models.yaml"
    path.write_text(text, encoding="utf-8")
    merged = load_models(path).profile("fixture-merged")
    assert merged.model_id == "fixture-model-c"
    assert merged.api_key_env == "FIXTURE_API_KEY"
    assert merged.prices == Prices(input=10.0, cache_read=1.0, output=100.0)


def test_not_utf8(tmp_path: Path) -> None:
    path = tmp_path / "models.yaml"
    path.write_bytes(b"schema_version: 1\nsource: \xff\xfe\n")
    with pytest.raises(ModelsConfigError, match="not valid UTF-8"):
        load_models(path)


@pytest.mark.parametrize(
    ("value", "got"),
    [
        (-0.01, "a negative number"),
        (float("inf"), "a non-finite number"),
        (float("nan"), "a non-finite number"),
        (True, "a boolean"),
        ("0.27", "a string"),
        (None, "null"),
    ],
)
def test_bad_price(tmp_path: Path, value, got: str) -> None:
    data = _valid_data()
    _first_profile(data)["price_usd_per_mtok"]["input"] = value
    with pytest.raises(ModelsConfigError) as err:
        load_models(_write(tmp_path, data))
    message = str(err.value)
    assert "price_usd_per_mtok.input" in message and got in message


@pytest.mark.parametrize("field", REQUIRED_PRICE_FIELDS)
def test_missing_price(tmp_path: Path, field: str) -> None:
    data = _valid_data()
    del _first_profile(data)["price_usd_per_mtok"][field]
    with pytest.raises(ModelsConfigError, match=f"missing field.*{field}"):
        load_models(_write(tmp_path, data))


def test_unknown_price_field(tmp_path: Path) -> None:
    data = _valid_data()
    _first_profile(data)["price_usd_per_mtok"]["batch"] = 0.1
    with pytest.raises(ModelsConfigError, match="unknown field.*batch"):
        load_models(_write(tmp_path, data))


def test_zero_prices_are_allowed(tmp_path: Path) -> None:
    data = _valid_data()
    _first_profile(data)["price_usd_per_mtok"] = {"input": 0, "cache_read": 0, "output": 0}
    prices = load_models(_write(tmp_path, data)).profile("fixture-openai").prices
    assert prices == Prices(input=0.0, cache_read=0.0, output=0.0, cache_write=None)


def test_max_output_tokens_is_optional() -> None:
    assert load_models(FIXTURE_FILE).profile("fixture-openai").max_output_tokens is None


def test_max_output_tokens_is_read(tmp_path: Path) -> None:
    data = _valid_data()
    _first_profile(data)["max_output_tokens"] = 64000
    assert load_models(_write(tmp_path, data)).profile("fixture-openai").max_output_tokens == 64000


@pytest.mark.parametrize(
    ("value", "got"),
    [(0, "a number below 1"), (-5, "a number below 1"), (True, "a boolean"),
     ("64000", "a string"), (1.5, "a number")],
)
def test_bad_max_output_tokens(tmp_path: Path, value, got: str) -> None:
    data = _valid_data()
    _first_profile(data)["max_output_tokens"] = value
    with pytest.raises(ModelsConfigError) as err:
        load_models(_write(tmp_path, data))
    message = str(err.value)
    assert "max_output_tokens" in message and got in message


def test_placeholder_value_is_rejected(tmp_path: Path) -> None:
    data = _valid_data()
    _first_profile(data)["model_id"] = "<model id from the provider's documentation>"
    with pytest.raises(ModelsConfigError, match="model_id: still the placeholder"):
        load_models(_write(tmp_path, data))


def test_example_file_has_the_schema_fields_and_only_placeholders() -> None:
    data = yaml.safe_load(EXAMPLE_FILE.read_text(encoding="utf-8"))
    assert tuple(data) == TOP_LEVEL_FIELDS
    assert data["schema_version"] == 1
    assert len(data["profiles"]) == 1
    ((name, profile),) = data["profiles"].items()
    assert tuple(profile) == PROFILE_FIELDS + OPTIONAL_PROFILE_FIELDS
    assert tuple(profile["price_usd_per_mtok"]) == REQUIRED_PRICE_FIELDS

    # Every other value is a <...> placeholder, so the example cannot be used by mistake.
    leaves = [data["price_table_version"], name]
    leaves += [value for key, value in profile.items() if key != "price_usd_per_mtok"]
    leaves += list(profile["price_usd_per_mtok"].values())
    assert len(leaves) == 12
    for value in leaves:
        assert isinstance(value, str) and value.startswith("<") and value.endswith(">"), value
    with pytest.raises(ModelsConfigError):
        load_models(EXAMPLE_FILE)


def test_read_api_key_returns_the_value() -> None:
    profile = load_models(FIXTURE_FILE).profile("fixture-openai")
    assert read_api_key(profile, {"FIXTURE_API_KEY": FIXTURE_SECRET}) == FIXTURE_SECRET


@pytest.mark.parametrize("environ", [{}, {"FIXTURE_API_KEY": ""}, {"FIXTURE_API_KEY": " \n"}])
def test_read_api_key_unset_or_empty(environ: dict) -> None:
    profile = load_models(FIXTURE_FILE).profile("fixture-openai")
    with pytest.raises(ModelsConfigError) as err:
        read_api_key(profile, environ)
    message = str(err.value)
    assert "FIXTURE_API_KEY" in message and "unset or empty" in message
    assert "fixture-openai" in message


@pytest.mark.parametrize(
    "value", [FIXTURE_SECRET + "\n", " " + FIXTURE_SECRET, FIXTURE_SECRET + "\t"]
)
def test_read_api_key_refuses_surrounding_whitespace(value: str) -> None:
    profile = load_models(FIXTURE_FILE).profile("fixture-openai")
    with pytest.raises(ModelsConfigError) as err:
        read_api_key(profile, {"FIXTURE_API_KEY": value})
    message = str(err.value)
    assert "FIXTURE_API_KEY" in message and "whitespace" in message
    assert FIXTURE_SECRET not in message


# "fx-7f3a" is one character short of MIN_SECRET_LENGTH; the second holds a control character.
@pytest.mark.parametrize("value", ["fx-7f3a", "fx-7f3a\x07c9"])
def test_read_api_key_refuses_what_the_scrub_would_refuse(value: str) -> None:
    profile = load_models(FIXTURE_FILE).profile("fixture-openai")
    with pytest.raises(ModelsConfigError) as err:
        read_api_key(profile, {"FIXTURE_API_KEY": value})
    message = str(err.value)
    assert "FIXTURE_API_KEY" in message and "scrub" in message
    assert "fx-7f3a" not in message


def test_read_api_key_reads_only_its_own_variable() -> None:
    profile = load_models(FIXTURE_FILE).profile("fixture-openai")
    with pytest.raises(ModelsConfigError) as err:
        read_api_key(profile, {"FIXTURE_OTHER_KEY": FIXTURE_SECRET})
    assert FIXTURE_SECRET not in str(err.value)


def test_read_api_key_defaults_to_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = load_models(FIXTURE_FILE).profile("fixture-openai")
    monkeypatch.setenv("FIXTURE_API_KEY", FIXTURE_SECRET)
    assert read_api_key(profile) == FIXTURE_SECRET
    monkeypatch.delenv("FIXTURE_API_KEY")
    with pytest.raises(ModelsConfigError):
        read_api_key(profile)
