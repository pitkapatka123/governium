"""Unit tests for ``scripts/ci/ai_lens_cost.py`` (T142 Pass-2 T-Q-02).

Fence the cost-cap arithmetic + the F1-A fail-CLOSED corrupted-cache
behavior. Uses real ``tmp_path`` fixtures — no mocks of the file-IO
surface so the test actually exercises the JSON load/save path
that runs in CI.

The cost helper is the load-bearing daily-cap gate for the AI lens:
if `_load` silently resets to zero spend on a corrupt cache, an
adversary or a flaky disk lets the cap silently bypass for the rest
of the month. These tests are the regression wall on that risk.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_COST_PATH = _REPO_ROOT / "scripts" / "ci" / "ai_lens_cost.py"


def _load_cost_module():
    spec = importlib.util.spec_from_file_location("_ai_lens_cost", _COST_PATH)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    # Register module so dataclass-style imports inside the module work
    sys.modules["_ai_lens_cost"] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def cost_mod():
    return _load_cost_module()


# -----------------------------------------------------------------
# Cost arithmetic — _compute_cost_usd
# -----------------------------------------------------------------


def test_input_token_cost_arithmetic(cost_mod):
    """1M input tokens at $15/M = $15.0000."""
    cost = cost_mod._compute_cost_usd(
        input_tokens=1_000_000,
        output_tokens=0,
        cache_read_tokens=0,
        cache_creation_tokens=0,
    )
    assert cost == pytest.approx(15.00, abs=1e-4)


def test_output_token_cost_arithmetic(cost_mod):
    """1M output tokens at $75/M = $75.0000."""
    cost = cost_mod._compute_cost_usd(
        input_tokens=0,
        output_tokens=1_000_000,
        cache_read_tokens=0,
        cache_creation_tokens=0,
    )
    assert cost == pytest.approx(75.00, abs=1e-4)


def test_cache_read_token_cost_arithmetic(cost_mod):
    """1M cache_read tokens at $1.50/M = $1.5000 (90% discount)."""
    cost = cost_mod._compute_cost_usd(
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=1_000_000,
        cache_creation_tokens=0,
    )
    assert cost == pytest.approx(1.50, abs=1e-4)


def test_cache_creation_token_cost_arithmetic(cost_mod):
    """1M cache_creation tokens at $18.75/M = $18.7500 (25% premium)."""
    cost = cost_mod._compute_cost_usd(
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
        cache_creation_tokens=1_000_000,
    )
    assert cost == pytest.approx(18.75, abs=1e-4)


def test_realistic_warm_call_cost(cost_mod):
    """Realistic warm call: 32K cached + 3K input + 1K output ≈ $0.17."""
    cost = cost_mod._compute_cost_usd(
        input_tokens=3_000,
        output_tokens=1_000,
        cache_read_tokens=32_000,
        cache_creation_tokens=0,
    )
    # 3000 * 15/M + 1000 * 75/M + 32000 * 1.5/M = 0.045 + 0.075 + 0.048 = 0.168
    assert cost == pytest.approx(0.168, abs=1e-3)


# -----------------------------------------------------------------
# Cap check — under cap
# -----------------------------------------------------------------


def _run_cost_subprocess(cache: Path, **kwargs: Any) -> subprocess.CompletedProcess:
    """Run the cost helper as a subprocess so sys.exit(2) is observable."""
    cmd = [
        sys.executable,
        str(_COST_PATH),
        "check",
        "--cache",
        str(cache),
        "--daily-cap-usd",
        "1.00",
    ]
    if "day" in kwargs:
        cmd += ["--day", kwargs["day"]]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def test_check_under_cap_exits_0(tmp_path: Path):
    """A cache with spend < cap exits 0."""
    cache = tmp_path / "cache.json"
    cache.write_text(
        json.dumps(
            {
                "month": "2026-05",
                "days": {"2026-05-17": {"calls": 1, "cost_usd": 0.50}},
            }
        ),
        encoding="utf-8",
    )
    result = _run_cost_subprocess(cache, day="2026-05-17")
    assert result.returncode == 0, result.stderr


def test_check_over_cap_exits_2(tmp_path: Path):
    """A cache with spend > cap exits 2 (cap-exceeded)."""
    cache = tmp_path / "cache.json"
    cache.write_text(
        json.dumps(
            {
                "month": "2026-05",
                "days": {"2026-05-17": {"calls": 5, "cost_usd": 1.50}},
            }
        ),
        encoding="utf-8",
    )
    result = _run_cost_subprocess(cache, day="2026-05-17")
    assert result.returncode == 2, result.stdout


def test_check_at_cap_exits_2(tmp_path: Path):
    """Exactly at-cap fires the cap (>= check, not >)."""
    cache = tmp_path / "cache.json"
    cache.write_text(
        json.dumps(
            {
                "month": "2026-05",
                "days": {"2026-05-17": {"calls": 5, "cost_usd": 1.00}},
            }
        ),
        encoding="utf-8",
    )
    result = _run_cost_subprocess(cache, day="2026-05-17")
    assert result.returncode == 2, result.stdout


# -----------------------------------------------------------------
# Cap check — file-absent case + corrupt-cache fail-CLOSED (F1-A)
# -----------------------------------------------------------------


def test_check_missing_file_treated_as_no_spend(tmp_path: Path):
    """File-absent → treated as 'no spend yet today' (exit 0).

    Distinct from file-exists-but-corrupt (which is fail-CLOSED).
    """
    cache = tmp_path / "no-such-file.json"
    assert not cache.exists()
    result = _run_cost_subprocess(cache, day="2026-05-17")
    assert result.returncode == 0, result.stderr


def test_check_corrupt_json_fails_closed_exit_2(tmp_path: Path):
    """Corrupted JSON cache exits 2 — F1-A regression wall.

    Previous behavior was a silent reset to ``{"days": {}}``, which
    let an adversary truncate the cache to force-bypass the cap for
    the rest of the month. Fixed in Pass-2.
    """
    cache = tmp_path / "corrupt.json"
    cache.write_text("{not valid json", encoding="utf-8")
    result = _run_cost_subprocess(cache, day="2026-05-17")
    assert result.returncode == 2, result.stdout
    # Diagnostic must reference fail-CLOSED so operator can grep for it.
    assert "fail-CLOSED" in result.stderr


def test_check_truncated_to_empty_string_fails_closed(tmp_path: Path):
    """An empty file (zero bytes) is JSON-invalid — fails CLOSED."""
    cache = tmp_path / "empty.json"
    cache.write_text("", encoding="utf-8")
    result = _run_cost_subprocess(cache, day="2026-05-17")
    assert result.returncode == 2, result.stdout


def test_check_unexpected_shape_fails_closed(tmp_path: Path):
    """Valid JSON but wrong shape (list, not dict) fails CLOSED."""
    cache = tmp_path / "wrong-shape.json"
    cache.write_text("[]", encoding="utf-8")
    result = _run_cost_subprocess(cache, day="2026-05-17")
    assert result.returncode == 2, result.stdout


def test_check_dict_without_days_key_fails_closed(tmp_path: Path):
    """Dict shape but missing the 'days' key still fails CLOSED."""
    cache = tmp_path / "no-days.json"
    cache.write_text('{"month": "2026-05"}', encoding="utf-8")
    result = _run_cost_subprocess(cache, day="2026-05-17")
    assert result.returncode == 2, result.stdout


# -----------------------------------------------------------------
# Bump — write path
# -----------------------------------------------------------------


def _run_bump_subprocess(
    cache: Path, day: str, tokens: dict[str, int]
) -> subprocess.CompletedProcess:
    cmd = [
        sys.executable,
        str(_COST_PATH),
        "bump",
        "--cache",
        str(cache),
        "--day",
        day,
        "--input-tokens",
        str(tokens["input"]),
        "--output-tokens",
        str(tokens["output"]),
        "--cache-read-tokens",
        str(tokens.get("cache_read", 0)),
        "--cache-creation-tokens",
        str(tokens.get("cache_creation", 0)),
    ]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def test_bump_creates_new_cache_file(tmp_path: Path):
    """Bump on a non-existent cache creates the file with day entry."""
    cache = tmp_path / "fresh.json"
    assert not cache.exists()
    result = _run_bump_subprocess(
        cache,
        "2026-05-17",
        {"input": 3000, "output": 1000, "cache_read": 32000},
    )
    assert result.returncode == 0, result.stderr
    data = json.loads(cache.read_text(encoding="utf-8"))
    assert data["month"] == "2026-05"
    assert "2026-05-17" in data["days"]
    day = data["days"]["2026-05-17"]
    assert day["calls"] == 1
    assert day["input_tokens"] == 3000
    assert day["output_tokens"] == 1000
    assert day["cache_read_tokens"] == 32000
    assert day["cost_usd"] > 0


def test_bump_accumulates_within_day(tmp_path: Path):
    """Two bumps on the same day add up; calls increments."""
    cache = tmp_path / "accum.json"
    _run_bump_subprocess(cache, "2026-05-17", {"input": 1000, "output": 500})
    _run_bump_subprocess(cache, "2026-05-17", {"input": 2000, "output": 1000})
    data = json.loads(cache.read_text(encoding="utf-8"))
    day = data["days"]["2026-05-17"]
    assert day["calls"] == 2
    assert day["input_tokens"] == 3000
    assert day["output_tokens"] == 1500


def test_bump_new_month_resets(tmp_path: Path):
    """Bump on a day in a new month resets the prior month's days."""
    cache = tmp_path / "rollover.json"
    _run_bump_subprocess(cache, "2026-05-31", {"input": 1000, "output": 500})
    _run_bump_subprocess(cache, "2026-06-01", {"input": 2000, "output": 1000})
    data = json.loads(cache.read_text(encoding="utf-8"))
    assert data["month"] == "2026-06"
    # Old month's day-key was dropped on month rollover
    assert "2026-05-31" not in data["days"]
    assert "2026-06-01" in data["days"]
