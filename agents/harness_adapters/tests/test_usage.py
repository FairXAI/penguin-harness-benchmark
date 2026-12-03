"""Tests for harness_adapters.common.usage (usage.json and the cost formula).

Every expected cost below is worked out by hand in the comment above it. The prices are the
fixture's, not any provider's real prices (tests/fixtures/models_fixture.yaml).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from harbor.models.agent.context import AgentContext, ModelUsage

from harness_adapters.common.models import Prices, load_models
from harness_adapters.common.usage import (
    USAGE_FIELDS,
    apply_to_context,
    build_usage,
    recompute_cost,
    write_usage,
)

FIXTURE_FILE = Path(__file__).parent / "fixtures" / "models_fixture.yaml"

# fixture-openai: input 10, cache_read 1, output 100 USD per million tokens.
PLAIN = Prices(input=10.0, cache_read=1.0, output=100.0)
# fixture.anthropic_2: input 20, cache_read 2, cache_write 25, output 200.
WITH_WRITE = Prices(input=20.0, cache_read=2.0, output=200.0, cache_write=25.0)


def _approx(value: float):
    return pytest.approx(value, rel=0, abs=1e-12)


def test_cost_without_cache_write_price() -> None:
    # uncached input = 1,000,000 - 400,000 = 600,000
    #   600,000 x  10 / 1e6 =  6.0
    #   400,000 x   1 / 1e6 =  0.4   (cache reads)
    #   200,000 x 100 / 1e6 = 20.0   (output)
    #   total               = 26.4
    cost, warnings = recompute_cost(
        PLAIN,
        n_input_tokens=1_000_000,
        n_cache_read_tokens=400_000,
        n_cache_write_tokens=None,
        n_output_tokens=200_000,
    )
    assert cost == _approx(26.4)
    assert warnings == []


def test_cache_writes_are_input_when_not_priced_separately() -> None:
    # No cache_write price, so the 100,000 written tokens stay in the uncached input:
    # same numbers as above, (600,000 x 10 + 400,000 x 1 + 200,000 x 100) / 1e6 = 26.4
    cost, warnings = recompute_cost(
        PLAIN,
        n_input_tokens=1_000_000,
        n_cache_read_tokens=400_000,
        n_cache_write_tokens=100_000,
        n_output_tokens=200_000,
    )
    assert cost == _approx(26.4)
    assert warnings == []


def test_cost_with_cache_write_price() -> None:
    # uncached input = 120,000 - 80,000 (read) - 30,000 (written) = 10,000
    #   10,000 x  20 / 1e6 = 0.20
    #   80,000 x   2 / 1e6 = 0.16   (cache reads)
    #   30,000 x  25 / 1e6 = 0.75   (cache writes)
    #    5,000 x 200 / 1e6 = 1.00   (output)
    #   total              = 2.11
    # Billing the writes twice would give 2.71 (40,000 uncached x 20 + the rest);
    # billing them at the input rate instead of the write price, 1.96.
    cost, warnings = recompute_cost(
        WITH_WRITE,
        n_input_tokens=120_000,
        n_cache_read_tokens=80_000,
        n_cache_write_tokens=30_000,
        n_output_tokens=5_000,
    )
    assert cost == _approx(2.11)
    assert warnings == []


def test_zero_tokens_cost_zero() -> None:
    cost, warnings = recompute_cost(
        PLAIN,
        n_input_tokens=0,
        n_cache_read_tokens=0,
        n_cache_write_tokens=0,
        n_output_tokens=0,
    )
    assert cost == 0.0
    assert warnings == []


@pytest.mark.parametrize("missing", ["n_input_tokens", "n_cache_read_tokens", "n_output_tokens"])
def test_unknown_count_gives_no_cost(missing: str) -> None:
    counts = {
        "n_input_tokens": 1000,
        "n_cache_read_tokens": 0,
        "n_cache_write_tokens": None,
        "n_output_tokens": 10,
    }
    counts[missing] = None
    cost, warnings = recompute_cost(PLAIN, **counts)
    assert cost is None
    assert warnings == [f"cost not recomputed: {missing} unknown"]


def test_unknown_cache_writes_matter_only_when_priced() -> None:
    counts = {
        "n_input_tokens": 1000,
        "n_cache_read_tokens": 0,
        "n_cache_write_tokens": None,
        "n_output_tokens": 0,
    }
    # 1,000 x 10 / 1e6 = 0.01
    assert recompute_cost(PLAIN, **counts) == (_approx(0.01), [])
    cost, warnings = recompute_cost(WITH_WRITE, **counts)
    assert cost is None
    assert warnings == ["cost not recomputed: n_cache_write_tokens unknown"]


@pytest.mark.parametrize(
    ("prices", "read", "write"),
    [
        (PLAIN, 1001, None),  # reads alone exceed the input
        (WITH_WRITE, 600, 401),  # reads + priced writes exceed the input
        (PLAIN, 600, 401),  # reads + unpriced writes exceed it too: the parser lost some
    ],
)
def test_cached_tokens_above_input_give_no_cost(prices: Prices, read: int, write) -> None:
    cost, warnings = recompute_cost(
        prices,
        n_input_tokens=1000,
        n_cache_read_tokens=read,
        n_cache_write_tokens=write,
        n_output_tokens=0,
    )
    assert cost is None
    assert len(warnings) == 1 and "exceed n_input_tokens" in warnings[0]


def test_cached_tokens_may_fill_the_whole_input() -> None:
    # uncached input = 1,000 - 600 (read) - 400 (written) = 0
    #   600 x  2 / 1e6 = 0.0012   (cache reads)
    #   400 x 25 / 1e6 = 0.0100   (cache writes)
    #   total          = 0.0112
    cost, warnings = recompute_cost(
        WITH_WRITE,
        n_input_tokens=1000,
        n_cache_read_tokens=600,
        n_cache_write_tokens=400,
        n_output_tokens=0,
    )
    assert cost == _approx(0.0112)
    assert warnings == []


@pytest.mark.parametrize("bad", [True, 1.0, "10"])
def test_counts_must_be_ints(bad) -> None:
    with pytest.raises(TypeError, match="n_output_tokens must be an int or None"):
        recompute_cost(
            PLAIN,
            n_input_tokens=10,
            n_cache_read_tokens=0,
            n_cache_write_tokens=None,
            n_output_tokens=bad,
        )


def test_counts_must_not_be_negative() -> None:
    with pytest.raises(ValueError, match="n_input_tokens must be >= 0"):
        recompute_cost(
            PLAIN,
            n_input_tokens=-1,
            n_cache_read_tokens=0,
            n_cache_write_tokens=None,
            n_output_tokens=0,
        )


def _profile(name: str = "fixture-openai"):
    return load_models(FIXTURE_FILE).profile(name)


def test_build_usage_fields_and_values() -> None:
    usage = build_usage(
        harness="fixture_harness",
        profile=_profile(),
        price_table_version="fixture-2000-01-01",
        source="fixture: totals from the result event",
        n_input_tokens=1_000_000,
        n_cache_read_tokens=400_000,
        n_cache_write_tokens=None,
        n_output_tokens=200_000,
        n_reasoning_tokens=50_000,
        n_requests=7,
        harness_reported_cost_usd=0.5,
        parse_warnings=["fixture: cache writes not reported"],
    )
    assert tuple(usage) == USAGE_FIELDS
    assert usage["schema_version"] == 1
    assert usage["harness"] == "fixture_harness"
    assert usage["model_id"] == "fixture-model-a"
    assert usage["source"] == "fixture: totals from the result event"
    assert usage["n_input_tokens"] == 1_000_000
    assert usage["n_cache_read_tokens"] == 400_000
    assert usage["n_cache_write_tokens"] is None
    assert usage["n_output_tokens"] == 200_000
    assert usage["n_reasoning_tokens"] == 50_000
    assert usage["n_requests"] == 7
    # The harness's own figure is kept, but never replaces the recomputed one.
    assert usage["harness_reported_cost_usd"] == 0.5
    assert usage["price_table_version"] == "fixture-2000-01-01"
    # Same counts as test_cost_without_cache_write_price: 26.4; reasoning is not priced again.
    assert usage["cost_usd_recomputed"] == _approx(26.4)
    assert usage["parse_warnings"] == ["fixture: cache writes not reported"]


def test_build_usage_keeps_unknowns_as_null_with_a_reason() -> None:
    usage = build_usage(
        harness="fixture_harness",
        profile=_profile("fixture.anthropic_2"),
        price_table_version="fixture-2000-01-01",
        source="fixture",
        n_input_tokens=None,
        n_cache_read_tokens=None,
        n_cache_write_tokens=None,
        n_output_tokens=None,
        parse_warnings=["fixture: no usage event in the log"],
    )
    for field in (
        "n_input_tokens",
        "n_cache_read_tokens",
        "n_cache_write_tokens",
        "n_output_tokens",
        "n_reasoning_tokens",
        "n_requests",
        "harness_reported_cost_usd",
        "cost_usd_recomputed",
    ):
        assert usage[field] is None, field
    assert usage["parse_warnings"] == [
        "fixture: no usage event in the log",
        "cost not recomputed: n_input_tokens, n_cache_read_tokens, n_output_tokens, "
        "n_cache_write_tokens unknown",
    ]


def _minimal_usage(**overrides):
    kwargs = {
        "harness": "fixture_harness",
        "profile": _profile(),
        "price_table_version": "fixture-2000-01-01",
        "source": "fixture",
        "n_input_tokens": 0,
        "n_cache_read_tokens": 0,
        "n_cache_write_tokens": None,
        "n_output_tokens": 0,
    }
    kwargs.update(overrides)
    return build_usage(**kwargs)


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), -0.01])
def test_build_usage_rejects_a_non_finite_or_negative_reported_cost(bad) -> None:
    with pytest.raises(ValueError, match="harness_reported_cost_usd must be finite and >= 0"):
        _minimal_usage(harness_reported_cost_usd=bad)


def test_build_usage_rejects_a_string_of_warnings() -> None:
    # A bare string would otherwise be split into one warning per character.
    with pytest.raises(TypeError, match="not one string"):
        _minimal_usage(parse_warnings="fixture warning")


def test_build_usage_rejects_non_string_warnings() -> None:
    with pytest.raises(TypeError, match="strings only"):
        _minimal_usage(parse_warnings=["fixture", 3])


def test_build_usage_accepts_any_iterable_of_warnings() -> None:
    usage = _minimal_usage(parse_warnings=(w for w in ["fixture a", "fixture b"]))
    assert usage["parse_warnings"] == ["fixture a", "fixture b"]


def test_write_usage_refuses_nan(tmp_path: Path) -> None:
    usage = _minimal_usage()
    usage["cost_usd_recomputed"] = float("nan")
    with pytest.raises(ValueError, match="not JSON compliant"):
        write_usage(tmp_path, usage)
    assert not (tmp_path / "usage.json").exists()


@pytest.mark.parametrize("bad", [True, "0.5"])
def test_build_usage_rejects_a_non_numeric_reported_cost(bad) -> None:
    with pytest.raises(TypeError, match="harness_reported_cost_usd"):
        build_usage(
            harness="fixture_harness",
            profile=_profile(),
            price_table_version="fixture-2000-01-01",
            source="fixture",
            n_input_tokens=0,
            n_cache_read_tokens=0,
            n_cache_write_tokens=None,
            n_output_tokens=0,
            harness_reported_cost_usd=bad,
        )


def test_build_usage_checks_the_unpriced_counts() -> None:
    with pytest.raises(TypeError, match="n_requests"):
        build_usage(
            harness="fixture_harness",
            profile=_profile(),
            price_table_version="fixture-2000-01-01",
            source="fixture",
            n_input_tokens=0,
            n_cache_read_tokens=0,
            n_cache_write_tokens=None,
            n_output_tokens=0,
            n_requests=1.5,
        )


def test_write_usage_round_trips(tmp_path: Path) -> None:
    usage = build_usage(
        harness="fixture_harness",
        profile=_profile(),
        price_table_version="fixture-2000-01-01",
        source="fixture",
        n_input_tokens=1000,
        n_cache_read_tokens=0,
        n_cache_write_tokens=None,
        n_output_tokens=0,
    )
    logs = tmp_path / "fixture_logs"
    logs.mkdir()
    path = write_usage(logs, usage)
    assert path == logs / "usage.json"
    text = path.read_text(encoding="utf-8")
    assert text.endswith("\n")
    loaded = json.loads(text)
    assert loaded == usage
    assert tuple(loaded) == USAGE_FIELDS


def test_write_usage_rejects_a_hand_made_dict(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="build_usage"):
        write_usage(tmp_path, {"schema_version": 1})
    assert not (tmp_path / "usage.json").exists()


def test_write_usage_does_not_follow_a_symlink(tmp_path: Path) -> None:
    usage = build_usage(
        harness="fixture_harness",
        profile=_profile(),
        price_table_version="fixture-2000-01-01",
        source="fixture",
        n_input_tokens=1000,
        n_cache_read_tokens=0,
        n_cache_write_tokens=None,
        n_output_tokens=0,
    )
    logs = tmp_path / "fixture_logs"
    logs.mkdir()
    outside = tmp_path / "fixture_outside.txt"
    outside.write_text("unchanged\n", encoding="utf-8")
    (logs / "usage.json").symlink_to(outside)
    with pytest.raises(OSError):
        write_usage(logs, usage)
    assert outside.read_text(encoding="utf-8") == "unchanged\n"


def test_write_usage_does_not_block_on_a_fifo(tmp_path: Path) -> None:
    usage = build_usage(
        harness="fixture_harness",
        profile=_profile(),
        price_table_version="fixture-2000-01-01",
        source="fixture",
        n_input_tokens=1000,
        n_cache_read_tokens=0,
        n_cache_write_tokens=None,
        n_output_tokens=0,
    )
    os.mkfifo(tmp_path / "usage.json")
    # No reader: the non-blocking open fails at once instead of waiting for one.
    with pytest.raises(OSError):
        write_usage(tmp_path, usage)
    reader = os.open(tmp_path / "usage.json", os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(OSError, match="not a regular file"):
            write_usage(tmp_path, usage)
    finally:
        os.close(reader)


# -- apply_to_context ---------------------------------------------------------------------


def _usage_for_context(**counts) -> dict:
    profile = load_models(FIXTURE_FILE).profile("fixture-openai")
    values = {"n_input_tokens": 1_000_000, "n_cache_read_tokens": 400_000, "n_output_tokens": 200_000}
    values.update(counts)
    return build_usage(harness="penguin", profile=profile, price_table_version="fixture-2000-01-01",
                       source="fixture", n_cache_write_tokens=None, harness_reported_cost_usd=99.0,
                       **values)


def test_apply_to_context_uses_the_recomputed_cost_and_one_model_key() -> None:
    # Same counts as test_cost_without_cache_write_price: 26.4 USD recomputed.
    context = AgentContext(cost_usd=99.0, model_usage={"other/name": ModelUsage(cost_usd=99.0)})
    apply_to_context(context, _usage_for_context(), "fixture-provider/fixture-model-a")
    assert (context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens) == (
        1_000_000, 400_000, 200_000)
    assert context.cost_usd == _approx(26.4)
    assert context.model_usage == {
        "fixture-provider/fixture-model-a": ModelUsage(
            n_input_tokens=1_000_000, n_cache_tokens=400_000, n_output_tokens=200_000,
            cost_usd=context.cost_usd)
    }


def test_apply_to_context_clears_model_usage_when_a_count_is_unknown() -> None:
    context = AgentContext(model_usage={"other/name": ModelUsage()})
    apply_to_context(context, _usage_for_context(n_output_tokens=None), "fixture-provider/fixture-model-a")
    assert context.n_output_tokens is None and context.cost_usd is None
    assert context.model_usage is None


@pytest.mark.parametrize("key", ["", "fixture-model-a", "/fixture", "fixture/"])
def test_apply_to_context_needs_provider_and_model(key: str) -> None:
    with pytest.raises(ValueError, match="<provider>/<model_id>"):
        apply_to_context(AgentContext(), _usage_for_context(), key)


def test_apply_to_context_takes_only_build_usage_output() -> None:
    usage = _usage_for_context()
    usage.pop("parse_warnings")
    with pytest.raises(ValueError, match="must come from build_usage"):
        apply_to_context(AgentContext(), usage, "fixture-provider/fixture-model-a")
