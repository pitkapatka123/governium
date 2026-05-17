# T142 Pass-2 T-Q-11 — semgrep fixture for rule 4:
# governium-dec019-zero-search-http-egress
#
# IMPORTANT: rule 4's paths.include is the LITERAL FILE NAMES
# `contract_agent/data/ingest.py` and `contract_agent/agent.py`.
# Test fixtures here will NOT match the include filter, so a
# scan on this file would never fire even if patterns match.
# `semgrep --test` MODE specifically overrides the include
# filter for the target file (the rule is forcibly applied to
# the test file). That's the design we exercise here.
#
# Run via: semgrep --test --config=.github/semgrep-rules/governium.yaml \
#   .github/semgrep-rules/tests/governium-rule-4-http-egress.py


import requests
import httpx
import urllib.request
import urllib3


def violation_1():
    # ruleid: governium-dec019-zero-search-http-egress
    return requests.get("https://example.com")


def violation_2():
    # ruleid: governium-dec019-zero-search-http-egress
    return requests.post("https://example.com", json={})


def violation_3():
    # ruleid: governium-dec019-zero-search-http-egress
    return httpx.get("https://example.com")


def violation_4():
    # ruleid: governium-dec019-zero-search-http-egress
    return urllib.request.urlopen("https://example.com")


def violation_5():
    # ruleid: governium-dec019-zero-search-http-egress
    return urllib3.PoolManager().request("GET", "https://example.com")


def session_violation():
    # ruleid: governium-dec019-zero-search-http-egress
    return requests.Session().get("https://example.com")


# --- Should NOT match (no HTTP egress) ---


def ok_local_read():
    # ok: governium-dec019-zero-search-http-egress
    with open("/tmp/foo") as f:
        return f.read()


def ok_string_only():
    # ok: governium-dec019-zero-search-http-egress
    return "https://example.com"
