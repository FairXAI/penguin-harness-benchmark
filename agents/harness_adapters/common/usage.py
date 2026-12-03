"""``usage.json``: token counts and recomputed cost, written the same way for every harness.

Each adapter parses its harness's own logs into the counts below, then calls `build_usage`,
`write_usage` and `apply_to_context` (which fills Harbor's AgentContext from the result). The cost is always recomputed from the model profile's price table
(`models.ModelProfile.prices`, USD per million tokens), never taken from the harness, so all
harnesses are priced by one formula. The harness's own figure, if any, is kept beside it.

Counts, as they go into the file:
- ``n_input_tokens``: all input tokens, cached ones included (Harbor's meaning of the field);
- ``n_cache_read_tokens``: the part of the input read from the provider's prompt cache;
- ``n_cache_write_tokens``: the part of the input written to the cache, if the harness says;
- ``n_output_tokens``: priced at the output rate as a whole, so it must include reasoning
  tokens; a parser whose harness reports them apart adds them in;
- ``n_reasoning_tokens``, ``n_requests``: recorded only, never priced.

Cost::

    uncached = n_input - n_cache_read - (n_cache_write if prices.cache_write is set else 0)
    cost = (uncached * input + n_cache_read * cache_read
            + n_cache_write * cache_write   # only when prices.cache_write is set
            + n_output * output) / 1_000_000

Without a ``cache_write`` price, cache writes are input tokens like any other and are billed
at the input rate. Either way, cache reads plus known cache writes must fit inside
``n_input_tokens``. A count the parser could not read is None, never 0; when the formula
needs it, or the counts do not add up, the cost is None and ``parse_warnings`` says why.
"""

from __future__ import annotations

import json
import math
import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from harbor.models.agent.context import AgentContext, ModelUsage

from harness_adapters.common.models import ModelProfile, Prices

SCHEMA_VERSION = 1
USAGE_FILE = "usage.json"

# Field order of usage.json.
USAGE_FIELDS = (
    "schema_version",
    "harness",
    "model_id",
    "source",
    "n_input_tokens",
    "n_cache_read_tokens",
    "n_cache_write_tokens",
    "n_output_tokens",
    "n_reasoning_tokens",
    "n_requests",
    "harness_reported_cost_usd",
    "price_table_version",
    "cost_usd_recomputed",
    "parse_warnings",
)


def recompute_cost(
    prices: Prices,
    *,
    n_input_tokens: int | None,
    n_cache_read_tokens: int | None,
    n_cache_write_tokens: int | None,
    n_output_tokens: int | None,
) -> tuple[float | None, list[str]]:
    """Return (cost in USD or None, warnings explaining a None)."""
    counts = {
        "n_input_tokens": n_input_tokens,
        "n_cache_read_tokens": n_cache_read_tokens,
        "n_cache_write_tokens": n_cache_write_tokens,
        "n_output_tokens": n_output_tokens,
    }
    for name, value in counts.items():
        _check_count(name, value)

    needed = ["n_input_tokens", "n_cache_read_tokens", "n_output_tokens"]
    if prices.cache_write is not None:
        needed.append("n_cache_write_tokens")
    missing = [name for name in needed if counts[name] is None]
    if missing:
        return None, [f"cost not recomputed: {', '.join(missing)} unknown"]

    if n_cache_read_tokens + (n_cache_write_tokens or 0) > n_input_tokens:
        return None, [
            "cost not recomputed: cached tokens exceed n_input_tokens, which must include them"
        ]
    cache_write = n_cache_write_tokens if prices.cache_write is not None else 0
    uncached = n_input_tokens - n_cache_read_tokens - cache_write
    total = (
        uncached * prices.input
        + n_cache_read_tokens * prices.cache_read
        + n_output_tokens * prices.output
    )
    if prices.cache_write is not None:
        total += cache_write * prices.cache_write
    return total / 1_000_000, []


def build_usage(
    *,
    harness: str,
    profile: ModelProfile,
    price_table_version: str,
    source: str,
    n_input_tokens: int | None,
    n_cache_read_tokens: int | None,
    n_cache_write_tokens: int | None,
    n_output_tokens: int | None,
    n_reasoning_tokens: int | None = None,
    n_requests: int | None = None,
    harness_reported_cost_usd: float | None = None,
    parse_warnings: Iterable[str] = (),
) -> dict[str, Any]:
    """Return the usage.json content; the parser's warnings come first."""
    _check_count("n_reasoning_tokens", n_reasoning_tokens)
    _check_count("n_requests", n_requests)
    if harness_reported_cost_usd is not None:
        if isinstance(harness_reported_cost_usd, bool) or not isinstance(
            harness_reported_cost_usd, (int, float)
        ):
            raise TypeError("harness_reported_cost_usd must be a number or None")
        if not math.isfinite(harness_reported_cost_usd) or harness_reported_cost_usd < 0:
            raise ValueError("harness_reported_cost_usd must be finite and >= 0")
    if isinstance(parse_warnings, str):
        raise TypeError("parse_warnings must be a list of strings, not one string")
    warnings = list(parse_warnings)
    if not all(isinstance(item, str) for item in warnings):
        raise TypeError("parse_warnings must contain strings only")
    cost, cost_warnings = recompute_cost(
        profile.prices,
        n_input_tokens=n_input_tokens,
        n_cache_read_tokens=n_cache_read_tokens,
        n_cache_write_tokens=n_cache_write_tokens,
        n_output_tokens=n_output_tokens,
    )
    usage = {
        "schema_version": SCHEMA_VERSION,
        "harness": harness,
        "model_id": profile.model_id,
        "source": source,
        "n_input_tokens": n_input_tokens,
        "n_cache_read_tokens": n_cache_read_tokens,
        "n_cache_write_tokens": n_cache_write_tokens,
        "n_output_tokens": n_output_tokens,
        "n_reasoning_tokens": n_reasoning_tokens,
        "n_requests": n_requests,
        "harness_reported_cost_usd": harness_reported_cost_usd,
        "price_table_version": price_table_version,
        "cost_usd_recomputed": cost,
        "parse_warnings": [*warnings, *cost_warnings],
    }
    return usage


def apply_to_context(context: AgentContext, usage: dict[str, Any], model_key: str) -> None:
    """Fill Harbor's AgentContext from ``usage`` the same way for every adapter (SPEC 5.3
    step 7): the token totals, ``cost_usd`` = the recomputed cost (never the harness's own
    figure), and ``model_usage`` = one entry keyed ``model_key``, the run's ``-m`` value
    ``<provider>/<model_id>``, which rsi's evaluation worker reads back. What the parent
    agent put in those fields is replaced. Harbor's ModelUsage cannot hold an unknown count,
    so ``model_usage`` is cleared when a count is None.
    """
    if tuple(usage) != USAGE_FIELDS:
        raise ValueError("usage must come from build_usage (fields or their order differ)")
    if not isinstance(model_key, str) or "/" not in model_key.strip("/"):
        raise ValueError("model_key must be <provider>/<model_id>")
    counts = (usage["n_input_tokens"], usage["n_cache_read_tokens"], usage["n_output_tokens"])
    context.n_input_tokens, context.n_cache_tokens, context.n_output_tokens = counts
    context.cost_usd = usage["cost_usd_recomputed"]
    if any(count is None for count in counts):
        context.model_usage = None
        return
    context.model_usage = {
        model_key: ModelUsage(
            n_input_tokens=counts[0],
            n_cache_tokens=counts[1],
            n_output_tokens=counts[2],
            cost_usd=usage["cost_usd_recomputed"],
        )
    }


def write_usage(logs_dir: str | Path, usage: dict[str, Any]) -> Path:
    """Write usage.json into the agent's log directory and return its path."""
    if tuple(usage) != USAGE_FIELDS:
        raise ValueError("usage must come from build_usage (fields or their order differ)")
    return write_json_file(Path(logs_dir) / USAGE_FILE, usage)


def write_json_file(path: str | Path, data: Any) -> Path:
    """Write ``data`` as JSON to ``path`` in an agent's log directory; return the path.

    The agent can write into its log directory, so whatever already sits at ``path`` is
    untrusted. O_NOFOLLOW refuses a symbolic link, which would send the write outside the
    directory. O_NONBLOCK and the regular-file check refuse a FIFO or a device instead of
    blocking on it; the file is truncated only after that check.
    """
    path = Path(path)
    # allow_nan=False: NaN and Infinity are not valid JSON.
    text = json.dumps(data, indent=2, allow_nan=False) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(f"{path.name} is not a regular file; not writing to it")
        handle.truncate(0)
        handle.write(text)
    return path


def _check_count(name: str, value: Any) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int or None")
    if value < 0:
        raise ValueError(f"{name} must be >= 0")
