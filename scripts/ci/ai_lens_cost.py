#!/usr/bin/env python3
"""AI lens cost-tracking helper (T142 Wave 2).

Reads / writes a small JSON cache that tracks daily Anthropic API spend
for the AI code-review workflow. Two subcommands:

    check  — exit 0 if today's spend < cap, 2 if cap is exceeded
    bump   — add a single call's cost to today's running total

Fail-CLOSED behavior: a corrupt or unreadable cache file makes
``check`` exit 2 (cap-exceeded equivalent) rather than reset to zero
spend. A silent zero-reset would let an adversary truncate the cache
to force-bypass the cap for the rest of the month; the cost of one
missed PR review is far less than the cost of a runaway month. ``bump``
shares the same _load helper and inherits the same fail-CLOSED
behavior — a write attempted on a corrupt cache also exits 2.

JSON cache schema (single file, gitignored):

    {
        "month": "2026-05",
        "days": {
            "2026-05-17": {
                "calls": 3,
                "input_tokens": 41234,
                "output_tokens": 1820,
                "cost_usd": 0.2475,
                "cache_read_tokens": 28100,
                "cache_creation_tokens": 12134
            }
        }
    }

Cost model (claude-opus-4-7 list pricing — verify before bumping):

    input:           $15 / 1M tokens
    output:          $75 / 1M tokens
    cache_read:      $1.50 / 1M tokens  (90% discount)
    cache_creation:  $18.75 / 1M tokens (25% premium)

Price table as of 2026-05-17 — see Anthropic pricing page at
https://www.anthropic.com/pricing#anthropic-api. Bump these constants
ONLY together with the model bump in ai-lens.py (_DEFAULT_MODEL).

The daily cap defaults to $1.00. Monthly ceiling is therefore <= $30.
Real spend is much lower with prompt caching — typical PR call lands
around $0.05-0.10 after the cache primer.

This file lives at scripts/ci/ai_lens_cost.py (underscore in the
filename so Python can import it; symlink-free).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import sys
from pathlib import Path

# claude-opus-4-7 list pricing per 1M tokens (USD).
_PRICE_INPUT_PER_M = 15.00
_PRICE_OUTPUT_PER_M = 75.00
_PRICE_CACHE_READ_PER_M = 1.50
_PRICE_CACHE_CREATION_PER_M = 18.75


def _load(cache_path: Path) -> dict:
    """Load + parse the cost-cache JSON file.

    Returns the canonical empty-state dict ``{"month": "", "days": {}}``
    when the file does not yet exist (first run of the month, or a
    fresh CI worker without a restored cache). Treats existence-of-no-
    file as a legitimate "no spend yet today" signal, distinct from
    file-exists-but-corrupt.

    Fail-CLOSED on corruption: if the file exists but cannot be parsed
    (OSError on read, json.JSONDecodeError on parse, plus any structural
    drift surfaced by the calling subcommand), the function does NOT
    silently reset to zero spend — that would let an adversary or a
    flaky filesystem force-bypass the cap for the rest of the month.
    Instead it writes a diagnostic to stderr and exits 2 (cap-exceeded
    equivalent). Cost of one missed PR review << cost of a runaway
    month from silent bypass.
    """
    if not cache_path.exists():
        return {"month": "", "days": {}}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        sys.stderr.write(
            f"::error::ai_lens_cost: cache file unreadable at {cache_path} ({exc}); "
            "fail-CLOSED (exit 2). Inspect the file manually OR delete it to reset.\n"
        )
        sys.exit(2)
    if not isinstance(data, dict) or "days" not in data:
        sys.stderr.write(
            f"::error::ai_lens_cost: cache file at {cache_path} has unexpected shape; "
            "fail-CLOSED (exit 2). Inspect the file manually OR delete it to reset.\n"
        )
        sys.exit(2)
    return data


def _save(cache_path: Path, data: dict) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _compute_cost_usd(
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
) -> float:
    cost = (
        input_tokens * _PRICE_INPUT_PER_M / 1_000_000
        + output_tokens * _PRICE_OUTPUT_PER_M / 1_000_000
        + cache_read_tokens * _PRICE_CACHE_READ_PER_M / 1_000_000
        + cache_creation_tokens * _PRICE_CACHE_CREATION_PER_M / 1_000_000
    )
    return round(cost, 6)


def _check(args: argparse.Namespace) -> int:
    cache_path = Path(args.cache)
    data = _load(cache_path)
    day = args.day or _dt.date.today().isoformat()
    today = data.get("days", {}).get(day, {})
    cost = float(today.get("cost_usd", 0.0))
    if cost >= args.daily_cap_usd:
        print(
            f"::warning::AI lens daily cost cap reached: {day} spent "
            f"${cost:.4f} >= cap ${args.daily_cap_usd:.2f} "
            f"(calls={today.get('calls', 0)})",
            file=sys.stderr,
        )
        return 2
    remaining = args.daily_cap_usd - cost
    print(
        f"AI lens daily budget OK: {day} spent ${cost:.4f} of "
        f"${args.daily_cap_usd:.2f} cap (remaining ${remaining:.4f}, "
        f"calls={today.get('calls', 0)})"
    )
    return 0


def _bump(args: argparse.Namespace) -> int:
    cache_path = Path(args.cache)
    data = _load(cache_path)
    day = args.day or _dt.date.today().isoformat()
    month = day[:7]
    if data.get("month") != month:
        # New month — reset everything; the operator's monthly ceiling
        # resets along with calendar time.
        data = {"month": month, "days": {}}
    days = data.setdefault("days", {})
    today = days.setdefault(
        day,
        {
            "calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "cost_usd": 0.0,
        },
    )
    today["calls"] = int(today.get("calls", 0)) + 1
    today["input_tokens"] = int(today.get("input_tokens", 0)) + args.input_tokens
    today["output_tokens"] = int(today.get("output_tokens", 0)) + args.output_tokens
    today["cache_read_tokens"] = int(today.get("cache_read_tokens", 0)) + args.cache_read_tokens
    today["cache_creation_tokens"] = (
        int(today.get("cache_creation_tokens", 0)) + args.cache_creation_tokens
    )
    today["cost_usd"] = float(today.get("cost_usd", 0.0)) + _compute_cost_usd(
        args.input_tokens,
        args.output_tokens,
        args.cache_read_tokens,
        args.cache_creation_tokens,
    )
    today["cost_usd"] = round(today["cost_usd"], 6)
    _save(cache_path, data)
    print(
        f"AI lens cost bump: {day} +input={args.input_tokens} "
        f"output={args.output_tokens} cache_read={args.cache_read_tokens} "
        f"cache_creation={args.cache_creation_tokens} → "
        f"day total ${today['cost_usd']:.4f} (calls={today['calls']})"
    )
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="AI lens cost tracker")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser("check", help="check today's spend vs cap")
    p_check.add_argument("--cache", required=True, help="path to JSON cache file")
    p_check.add_argument("--day", default=None, help="YYYY-MM-DD; defaults to today UTC")
    p_check.add_argument("--daily-cap-usd", type=float, default=1.00, help="daily cap in USD")
    p_check.set_defaults(func=_check)

    p_bump = sub.add_parser("bump", help="add a single call's cost")
    p_bump.add_argument("--cache", required=True)
    p_bump.add_argument("--day", default=None)
    p_bump.add_argument("--input-tokens", type=int, required=True)
    p_bump.add_argument("--output-tokens", type=int, required=True)
    p_bump.add_argument("--cache-read-tokens", type=int, default=0)
    p_bump.add_argument("--cache-creation-tokens", type=int, default=0)
    p_bump.set_defaults(func=_bump)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
