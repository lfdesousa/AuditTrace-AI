"""ADR-048 ingestion content-control — closed-set constants.

Owns the closed-set enums for the scanner pipeline:

- ``_SCAN_STATUS_CODES`` — values written into ``memory_items.scan_status``
  by the upload route (``pending_scan``) and the verdict consumer
  (``scanning`` / ``scanned_clean`` / ``rejected_malware`` / ``scan_failed``
  / ``scan_unrecoverable``). Closed set; new values require an ADR
  amendment.

- ``_EVENT_CLASS_VALUES`` — values written into ``interactions.event_class``.
  ``"interaction"`` is the existing behaviour (chat/tool calls); ``"security"``
  is added by ADR-048's verdict consumer to distinguish content-control
  audit rows from interaction audit rows so SOC tooling can alert on
  ``rejected_malware`` rows without scanning every interaction row.

The constants are kept here (rather than inline in routes/memory.py) per
the ``memory_pdf`` precedent — domain-specific closed sets live in a
domain-specific module, re-exported from routes/memory.py for the test
pattern (``from audittrace.routes.memory import _SCAN_STATUS_CODES``).

The verdict-consumer path that *writes* these values is shipped in PR-B4
(blocked on PR-A3); this module's purpose in PR-B1 is to lock the
closed-set contract and pin it via tests so PR-B4 can't drift.
"""

from __future__ import annotations

# ── ADR-048 §Failure modes table — six states ──────────────────────────
# pending_scan       → memory-server has PUT to quarantine/, awaiting
#                      content-control to pull from the scan-request
#                      Redis Stream
# scanning           → content-control has claimed the request
# scanned_clean      → verdict.kind == clean; object promoted to
#                      episodic/papers/ and safe to /memory/index
# rejected_malware   → verdict.kind == rejected; quarantine object
#                      deleted; SECURITY audit row emitted
# scan_failed        → verdict.kind == scan_failed; transient scanner
#                      error; entry remains pending for retry
# scan_unrecoverable → max_deliveries exceeded; entry moved to DLQ
_SCAN_STATUS_CODES: frozenset[str] = frozenset(
    {
        "pending_scan",
        "scanning",
        "scanned_clean",
        "rejected_malware",
        "scan_failed",
        "scan_unrecoverable",
    }
)

# ── ADR-048 §Audit trail integration — event_class enum on interactions ──
# "interaction" — the legacy implicit value (chat completions, tool
# calls). Backfilled as the default for migration 012.
# "security"    — content-control verdict propagation (clean and
# rejected outcomes both produce rows; SOC alerting filters on this).
# "assessment"  — ADR-058 recursive self-audit: the recorder's own
# security-assessment recorded as first-class events, distinct from
# runtime "security" verdicts so SOC alerting does not page on the
# recorder's self-review rows.
# "memory_access" — ADR-062 §5 (WU-A4): every /memory/* read/list/write/
# delete emits a first-class audit row so "reading the recorder is
# recorded" extends to the recorder's own knowledge base, not just chat
# completions. Written by ``services/memory_audit.py``.
# "acl_authz" — Sovereign Authorization Layer EPIC, ACL 2b-core-B: every
# sovereign ACL write attempt (successful or denied) emits a first-class
# audit row via ``services/console_acl/_audit.py``. Registered at FOUR
# sites (this module's own ``EVENT_CLASS_ACL_AUTHZ`` constant below,
# routes/memory.py's re-export, routes/audit.py's Query description,
# db/models.py's column docstring) — registering in only one of the four
# was ACL WU-1's F1 defect in new clothes. ``EVENT_CLASS_ACL_AUTHZ`` is a
# NAMED, PUBLIC constant (not a bare literal buried in the frozenset
# below) specifically so ``services/console_acl/_audit.py`` can IMPORT
# it rather than duplicate the string — a fix-round-1 correction: the
# original cut defined its own separate ``"acl_authz"`` literal in
# ``_audit.py`` with a docstring claiming it was "imported everywhere it
# is registered", which was false (this module used to carry only a
# bare literal). A duplicated literal is exactly the drift risk ACL
# WU-1's F1 already proved this codebase does not get for free.
EVENT_CLASS_ACL_AUTHZ = "acl_authz"
# "image_gen" — IMAGES-AUDITED: every call of ``POST /v1/images/generations``
# (success and every refusal), written by ``routes/images.py``. Same four sites as
# ``acl_authz`` above.
EVENT_CLASS_IMAGE_GEN = "image_gen"
# "web_search" and "policy_change" — B6 WEB-SEARCH-AUDITED: every call of
# ``POST /v1/web/search`` (success and every refusal) and every write of the web-search
# read policy, written by ``routes/web_search.py`` and ``routes/web_search_policy.py``.
# Named constants, imported by both routes; the literals are written here only.
EVENT_CLASS_WEB_SEARCH = "web_search"
EVENT_CLASS_POLICY_CHANGE = "policy_change"
# "image_ingest" — IR-1: one row per accepted or refused file at intake and one per
# image verdict (``services/image_ingest/audit_row.py``).
EVENT_CLASS_IMAGE_INGEST = "image_ingest"

_EVENT_CLASS_VALUES: frozenset[str] = frozenset(
    {
        "interaction",
        "security",
        "assessment",
        "memory_access",
        EVENT_CLASS_ACL_AUTHZ,
        EVENT_CLASS_IMAGE_GEN,
        EVENT_CLASS_WEB_SEARCH,
        EVENT_CLASS_IMAGE_INGEST,
        EVENT_CLASS_POLICY_CHANGE,
    }
)

__all__ = [
    "_EVENT_CLASS_VALUES",
    "_SCAN_STATUS_CODES",
    "EVENT_CLASS_ACL_AUTHZ",
    "EVENT_CLASS_IMAGE_GEN",
    "EVENT_CLASS_POLICY_CHANGE",
    "EVENT_CLASS_WEB_SEARCH",
]
