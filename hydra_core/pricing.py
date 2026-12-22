"""Model pricing table + call-cost estimation (B8 fix support).

``hydra_core`` stays runtime-agnostic: this module knows *rates*, not any
vendor's billing API, and imports no provider SDK.

A host result that reports ``tokens_in``/``tokens_out``/``model`` but not a
measured ``cost_usd`` can still be *priced* here so the budget tripwires
(``should_downgrade_model`` / ``should_block_for_budget``) see an honest
estimate instead of silently treating the call as free. See
``hydra_core.governance.record_cost`` (``source="estimated"``) for how a
priced call is folded into the ledger.

Resolution order for a model id's rate:
  1. an operator override file at ``<HYDRA_HOME>/pricing.json``, merged OVER
     the built-in table (an id present in the override wins).
  2. the built-in table below.

``HYDRA_HOME`` is resolved from ``os.environ`` **at call time**, inside
``_load_override_table``, never at import — unlike ``hydra_core/memory.py``
(module-level ``HYDRA_HOME = os.environ.get(...)``), which forces
``tests/conftest.py`` to compensate for the stale binding. Reading the env var
per-call means a test (or host) that sets ``HYDRA_HOME`` after this module has
already been imported still gets the override.

A model id absent from both tables is NOT an error: ``get_rate``/``price_call``
return ``None``, which callers must treat as *unmeasured*, never as free. A
malformed or unreadable override file is also not an error: it is ignored and
the built-in table is used.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .strict_json import is_non_finite_float


@dataclass(frozen=True)
class ModelRate:
    """Per-million-token USD rates, mirroring vendor list pricing.

    ``cache_write_per_mtok``/``cache_read_per_mtok`` default to 0.0 for a
    vendor/model that publishes no separate cache rate (a cache-token count
    of 0 then contributes nothing, which is the correct behaviour for a
    model with no cache tier).
    """

    input_per_mtok: float
    output_per_mtok: float
    cache_write_per_mtok: float = 0.0
    cache_read_per_mtok: float = 0.0


# Seeded with the model ids this repo already names:
#   - Claude ids: Anthropic's published list rates (vendor pricing page,
#     checked 2026-12-22), per Mtok: input, output, 5-minute cache write,
#     cache read.
#   - codex judge pins from ``host_bridge._STATIC_JUDGE_MODEL_PINS["codex"]``.
#   - agy (gemini) judge pins from
#     ``host_bridge._STATIC_JUDGE_MODEL_PINS["agy"]``.
_BUILTIN_RATES: dict[str, ModelRate] = {
    "claude-opus-5-6": ModelRate(4.0, 20.0, 5.0, 0.20),
    "claude-opus-5-5": ModelRate(4.0, 20.0, 5.0, 0.20),
    "claude-sonnet-5-6": ModelRate(2.0, 10.0, 2.50, 0.10),
    "claude-sonnet-5-5": ModelRate(2.0, 10.0, 2.50, 0.10),
    "claude-opus-5": ModelRate(5.0, 25.0, 6.25, 0.50),
    "claude-sonnet-5": ModelRate(2.0, 10.0, 2.50, 0.20),
    "claude-fable-5-1": ModelRate(10.0, 50.0, 12.50, 0.25),
    "claude-haiku-4-5-20251001": ModelRate(1.0, 5.0, 1.25, 0.10),
    "gpt-5.6-terra": ModelRate(1.75, 14.0),
    "gpt-5.6-sol": ModelRate(1.75, 14.0),
    "gemini-3.8-flash-medium": ModelRate(0.30, 2.50),
    "gemini-3.1-pro-high": ModelRate(1.25, 10.0),
}


_CONTEXT_1M_SUFFIX = "[1m]"


def _load_override_table() -> dict[str, ModelRate]:
    """Read ``<HYDRA_HOME>/pricing.json``, resolved from ``os.environ`` NOW.

    Returns ``{}`` on any error — missing file, unreadable path, malformed
    JSON, or a per-model entry with the wrong shape — so a bad override file
    never crashes the engine; it just means no override applies.
    """
    home = os.environ.get("HYDRA_HOME") or str(Path.home() / ".hydra")
    path = Path(home) / "pricing.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — missing/unreadable/malformed file: no override
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, ModelRate] = {}
    for model_id, spec in raw.items():
        if not isinstance(spec, dict):
            continue
        try:
            candidate = ModelRate(
                input_per_mtok=float(spec["input_per_mtok"]),
                output_per_mtok=float(spec["output_per_mtok"]),
                cache_write_per_mtok=float(spec.get("cache_write_per_mtok", 0.0)),
                cache_read_per_mtok=float(spec.get("cache_read_per_mtok", 0.0)),
            )
        except Exception:  # noqa: BLE001 — one bad entry does not poison the rest
            continue
        # Cross-vendor judge finding (follow-up round, HIGH -- rule fix, not
        # a second patch): a NEGATIVE or non-finite rate component is a
        # BROKEN entry, the same class this except-clause already guards
        # against for a structurally malformed one (wrong type, missing
        # key) -- it just wasn't checked. Reject it here, at the ONE seam
        # every consumer of `get_rate`/`price_call` shares, rather than
        # letting a broken rate reach the multiplication in `price_call`
        # and get floored into a confident (wrong) $0.00 -- see
        # `_rate_is_priceable`'s docstring for the full "measured only on
        # positive evidence" rule this belongs to.
        if not _rate_is_priceable(candidate):
            continue
        out[str(model_id)] = candidate
    return out


def _rate_is_priceable(rate: ModelRate) -> bool:
    """A rate is usable to PRICE a call only if every field is a genuine,
    non-negative, finite number.

    This is the seam `price_call` uses to distinguish "priced as
    genuinely zero" (a real, trustworthy rate applied to zero tokens, or a
    model with no cache tier) from "could not price" (a negative or
    non-finite rate component -- a broken/hostile ``pricing.json``
    override, or any future rate source). Checked both here (so a broken
    OVERRIDE entry never even enters the resolvable table -- same
    treatment as a structurally malformed entry) and again in `price_call`
    itself (defense in depth for any future rate source that doesn't route
    through `_load_override_table`).
    """
    return all(
        isinstance(v, (int, float))
        and not isinstance(v, bool)
        and not is_non_finite_float(float(v))
        and v >= 0
        for v in (rate.input_per_mtok, rate.output_per_mtok,
                  rate.cache_write_per_mtok, rate.cache_read_per_mtok)
    )


def get_rate(model_id: str) -> Optional[ModelRate]:
    """Resolve ``model_id``'s rate: override table wins, else builtin, else None.

    Claude Code reports 1M-context ids as ``<id>[1m]``, which costs the same
    as ``<id>``. An exact match wins; only without one is a single trailing
    ``[1m]`` stripped and the lookup repeated. No other fuzzy matching.
    """
    overrides = _load_override_table()
    candidates = [model_id]
    if model_id.endswith(_CONTEXT_1M_SUFFIX):
        candidates.append(model_id[: -len(_CONTEXT_1M_SUFFIX)])
    for candidate in candidates:
        if candidate in overrides:
            return overrides[candidate]
        if candidate in _BUILTIN_RATES:
            return _BUILTIN_RATES[candidate]
    return None


def price_call(
    model_id: str,
    tokens_in: int,
    tokens_out: int,
    *,
    cache_write_tokens: int = 0,
    cache_read_tokens: int = 0,
) -> Optional[float]:
    """Price one call's token usage in USD, or ``None`` if it CANNOT be
    priced -- an unknown model, a broken rate, or a non-finite result.

    ``None`` is NOT an error — callers (``hydra_core/host_bridge.py``,
    ``hydra_core/transcript_cost.py``) must treat it as *unmeasured*, never
    as a free ($0.0) call. This is the single distinction the "measured
    only on positive evidence" rule (cross-vendor judge finding, follow-up
    round, HIGH) needs from this function: a returned float is a
    genuinely-priced, trustworthy number (including a real ``0.0`` -- e.g.
    zero tokens against a valid rate, or a model with no cache tier);
    ``None`` means pricing did not happen at all. Every caller may treat
    "not None" as sufficient evidence for `source="estimated"` BECAUSE this
    function enforces that distinction here, once, rather than each caller
    re-deriving it from a possibly-floored number.

    Cross-vendor judge finding (follow-up round, HIGH): the PREVIOUS
    version of this function computed the total first and then FLOORED a
    negative result to ``0.0`` -- turning a broken/hostile rate (or a
    negative token count from a caller that skipped
    ``squad_node.coerce_untrusted_count``'s clamp) into a confidently
    "priced" $0.00, indistinguishable from a genuine free call. A floor
    that turns a broken input into a plausible number is exactly the
    failure mode this whole stage has been about. Fixed by validating the
    RATE itself (`_rate_is_priceable`) before ever multiplying: with a
    validated non-negative rate and non-negative (clamped) token counts,
    the computed total is mathematically guaranteed non-negative, so
    there is no floor left to apply -- only a finiteness check against
    overflow, which (like an invalid rate) degrades to ``None``.
    """
    rate = get_rate(model_id)
    if rate is None or not _rate_is_priceable(rate):
        return None
    _tokens_in = max(tokens_in, 0)
    _tokens_out = max(tokens_out, 0)
    _cache_write = max(cache_write_tokens, 0)
    _cache_read = max(cache_read_tokens, 0)
    cost = (
        _tokens_in * rate.input_per_mtok
        + _tokens_out * rate.output_per_mtok
        + _cache_write * rate.cache_write_per_mtok
        + _cache_read * rate.cache_read_per_mtok
    ) / 1_000_000.0
    if is_non_finite_float(cost) or cost < 0.0:
        return None
    return round(cost, 8)
