"""
P1-11 audit fix — lazy-import invariant (T09).

DEC-053 requires that importing contract_agent.agent does NOT
transitively import any module under contract_agent.data.external.
The external provider modules drag in urllib3 + xml.etree.ElementTree
+ the SPARQL / Atom parsing machinery. On cold start this adds
~200ms of import time that every Lambda invocation would pay
regardless of whether the external case-law tool ran.

The router itself is imported lazily via a local ``from
.data.external.router import search_external`` inside
``execute_tool``'s ``search_external_case_law`` branch. This test
pins that contract: any future refactor that moves an external
import up to module level will trip here.

Test isolation note: these tests use a subprocess to run a fresh
Python interpreter, so flushing sys.modules cannot leak stale
references to unrelated tests that patch
``contract_agent.tools.orchestrator.llm_client.invoke`` or similar.
The previous version of this file used ``del sys.modules[...]``
in the same process, which caused subsequent tests to bind the
patch target to a re-imported module object while the orchestrator
code still held the old reference — flaky failures in
test_orchestrator.py::test_classifier_exception_returns_safe_fallback.

Run from project root:
    python -m pytest tests/test_lazy_imports.py -v
"""
from __future__ import annotations

import subprocess
import sys


def _run_in_subprocess(script: str) -> tuple[int, str, str]:
    """Execute ``script`` in a fresh Python interpreter. Returns
    (returncode, stdout, stderr). Using a subprocess gives each
    test a hermetic module namespace that cannot leak sys.modules
    mutations back into the parent pytest session."""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc.returncode, proc.stdout, proc.stderr


def test_agent_import_does_not_trigger_external_import():
    """DEC-053: ``import contract_agent.agent`` MUST NOT pull in
    any contract_agent.data.external.* module. The router is
    imported on-demand inside execute_tool's search_external_case_law
    branch, never at module top-level."""
    script = (
        "import sys\n"
        "import contract_agent.agent\n"
        "leaked = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.startswith('contract_agent.data.external')\n"
        ")\n"
        "if leaked:\n"
        "    raise SystemExit('LEAKED: ' + ','.join(leaked))\n"
        "print('OK')\n"
    )
    rc, stdout, stderr = _run_in_subprocess(script)
    assert rc == 0, (
        f"Lazy-import discipline violated (DEC-053): "
        f"stderr={stderr!r} stdout={stdout!r}"
    )
    assert "OK" in stdout


def test_handler_import_does_not_trigger_external_provider_import():
    """Same invariant for contract_agent.handler — the chat handler
    is the production cold-start entry point and must not transitively
    pull in urllib3 / xml.etree via the provider modules. The
    erasure path's external sweep uses only the DynamoDB query API,
    no provider imports.

    Cycle-2 P2-3 (R08): widened the prefix from
    ``contract_agent.data.external.providers`` to
    ``contract_agent.data.external`` to match the agent-level test.
    The earlier narrower check would have permitted a regression
    that imported router.py / cache.py / budget.py at handler
    module-top-level — all of which transitively drag in the cold-
    start-expensive dependencies the lazy-import discipline was
    written to prevent.

    Allowlist exception: ``contract_agent.data.external.types`` is
    a cheap pure-dataclass + string-constants module with no side
    effects, no HTTP deps, and no urllib3 import. The handler's
    erasure sweep can safely import it at module level without
    touching cold-start budget."""
    script = (
        "import sys\n"
        "import contract_agent.handler\n"
        "leaked = sorted(\n"
        "    m for m in sys.modules\n"
        "    if m.startswith('contract_agent.data.external')\n"
        "    and m != 'contract_agent.data.external'\n"
        "    and m != 'contract_agent.data.external.types'\n"
        ")\n"
        "if leaked:\n"
        "    raise SystemExit('LEAKED: ' + ','.join(leaked))\n"
        "print('OK')\n"
    )
    rc, stdout, stderr = _run_in_subprocess(script)
    assert rc == 0, (
        f"Lazy-import discipline violated: "
        f"stderr={stderr!r} stdout={stdout!r}"
    )
    assert "OK" in stdout


def test_external_modules_importable_on_demand():
    """Verify the lazy path still WORKS when explicitly triggered —
    the router must be importable on-demand without further
    monkey-patching. This is the positive control for the negative
    assertion above."""
    script = (
        "import contract_agent.data.external.router as r\n"
        "assert hasattr(r, 'search_external')\n"
        "print('OK')\n"
    )
    rc, stdout, stderr = _run_in_subprocess(script)
    assert rc == 0, f"External router not importable: {stderr}"
    assert "OK" in stdout
