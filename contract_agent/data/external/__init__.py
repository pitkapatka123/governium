# ============================================================
# Governium — External case-law search module
# Ref: ADR Phase C (external case-law search escalation tool)
#
# DEC-053 — LAZY IMPORTS ONLY. This package is intentionally empty
# so that importing contract_agent.agent does NOT pull in urllib3,
# xml.etree, the provider modules, or the router. The first query
# that actually escalates to external search pays the one-time
# ~200ms import cost inside router.search_external(); every warm
# call in the same Lambda container is then free.
#
# Do NOT add provider re-exports here. Do NOT add `from .router
# import search_external`. The DEC-053 guarantee is that
# `import contract_agent.agent` does not transitively import anything
# under contract_agent.data.external at module load time.
#
# DEC-041..DEC-053 cover the full architecture of this package:
#   - DEC-041 URL allowlist enforced at call time
#   - DEC-042 Cache HMAC integrity
#   - DEC-043 3-level killswitch hierarchy
#   - DEC-044 Network-layer egress allowlist (infra territory)
#   - DEC-045 Tenant-scoped SHA-256 cache keys
#   - DEC-046 GDPR Art.17 erasure covers EXTCACHE# / EXTBUDGET#
#   - DEC-047 Dynamic TOOL_DEFINITIONS escalation gate
#   - DEC-048 Confidence-driven escalation reads existing field
#   - DEC-049 Bilingual keyword-based case-law detection (superseded by DEC-062)
#   - DEC-050 Fail-open infra / fail-closed content
#   - DEC-051 MAX_EXTERNAL_SEARCHES=3 separate from MAX_SEARCHES=4
#   - DEC-052 ThreadPoolExecutor, sync ABC
#   - DEC-053 Lazy imports (this file)
# ============================================================
