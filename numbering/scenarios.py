"""Scenario replays: crashes, proxy duplicates, late returns.

Each scenario drives a :class:`~numbering.durable.DurableService` through a
scripted sequence and returns a ledger: the journal length, the final metrics,
and one entry per gap naming its source.  Scenarios are deterministic, so the
same script always produces the same ledger — that is the point: the recovery
answer is a function of durable state, not of what the caller happened to
remember.
"""

from .durable import DurableService
from .service import AUD, ORD, Tenant


TENANTS = [Tenant("acme", ORD), Tenant("auditco", AUD)]


def fresh(path, fsync=False):
    return DurableService.open(TENANTS, path, fsync=fsync)


def _ledger(svc, path, note):
    return {
        "note": note,
        "journal_records": svc.journal.seq,
        "metrics": svc.metrics(),
        "gaps": svc.gaps(),
        "receipts": {c: r["seq"] for c, r in svc.core.state.receipts.items()},
    }


# --------------------------------------------------------------------------
# A. applicant crashes between "committed" and "acknowledged"
# --------------------------------------------------------------------------
def applicant_crash(path):
    """The record reaches disk; the reply does not reach the applicant."""
    s = fresh(path)
    s.submit({"kind": "reserve", "tenant": "acme", "count": 4, "corr": "crash-r"})
    s.submit({"kind": "confirm", "tenant": "acme", "lo": 1, "hi": 2,
              "corr": "crash-c"})
    s.close()

    # Restart. The applicant re-synchronises from the receipt table: it can
    # tell that crash-r committed, so it must NOT blindly retry a new block.
    r = DurableService.recover(TENANTS, path)
    seen = r.receipt("crash-r")
    assert seen is not None and seen.seq == 1
    # It replays the same submission and gets the same receipt (not a second
    # block), then finalises the remaining gap deliberately.
    replay = r.submit({"kind": "reserve", "tenant": "acme", "count": 4,
                       "corr": "crash-r"})
    assert replay["repeated"] is True and replay["lo"] == 1
    r.submit({"kind": "abandon", "target": "crash-r", "corr": "abandon-r"})
    ledger = _ledger(r, path, "applicant-crash-known-commit")
    r.close()
    return ledger


# --------------------------------------------------------------------------
# B. applicant crashes *before* its reservation reached disk
# --------------------------------------------------------------------------
def applicant_crash_before_commit(path):
    """State on disk is the pre-attempt state, so a retry is safe."""
    s = fresh(path)
    s.submit({"kind": "reserve", "tenant": "acme", "count": 2, "corr": "keep"})
    s.close()

    # Simulate the failed attempt by starting from a copy with only the
    # first record: the state a restart would actually see.
    truncated = path + ".trunc"
    with open(path, "rb") as src, open(truncated, "wb") as dst:
        dst.write(src.readline())
    r = DurableService.open(TENANTS, truncated)
    assert r.receipt("failed") is None
    out = r.submit({"kind": "reserve", "tenant": "acme", "count": 2, "corr": "failed"})
    assert out["lo"] == 3          # continues after the surviving reservation
    ledger = _ledger(r, truncated, "applicant-crash-before-commit")
    r.close()
    return ledger


# --------------------------------------------------------------------------
# C. proxy duplicate submission
# --------------------------------------------------------------------------
def proxy_duplicate(path):
    """The proxy fans out one applicant request three times."""
    s = fresh(path)
    ev = {"kind": "reserve", "tenant": "acme", "count": 3, "corr": "px-9"}
    first = s.submit(ev)
    dup1 = s.submit(ev)
    dup2 = s.submit(ev)
    assert first["lo"] == 1 and dup1["repeated"] and dup2["repeated"]
    s.submit({"kind": "confirm", "tenant": "acme", "lo": 1, "hi": 3,
              "corr": "px-c"})
    ledger = _ledger(s, path, "proxy-duplicate")
    s.close()
    return ledger


# --------------------------------------------------------------------------
# D. expiry, then a return that arrives after the deadline
# --------------------------------------------------------------------------
def late_return(path):
    """The caller returns after expiry; the late return is recorded, not lost."""
    s = fresh(path)
    s.submit({"kind": "reserve", "tenant": "acme", "count": 5, "deadline": 100,
              "corr": "lr-r"})
    s.submit({"kind": "confirm", "tenant": "acme", "lo": 1, "hi": 2,
              "corr": "lr-c"})
    s.submit({"kind": "expire", "now": 101, "corr": "lr-e"})
    late = s.submit({"kind": "return", "tenant": "acme", "lo": 3, "hi": 5,
                     "corr": "lr-return-late"})
    assert late["late"] is True
    ledger = _ledger(s, path, "late-return-after-expiry")
    s.close()
    return ledger


# --------------------------------------------------------------------------
# E. audit tenant: strictly increasing confirmations, out-of-order refused
# --------------------------------------------------------------------------
def audit_strict_order(path):
    s = fresh(path)
    s.submit({"kind": "reserve", "tenant": "auditco", "count": 1, "corr": "au1"})
    s.submit({"kind": "reserve", "tenant": "auditco", "count": 1, "corr": "au2"})
    s.submit({"kind": "confirm", "tenant": "auditco", "lo": 1, "corr": "ac1"})
    backward = s.attempt({"kind": "confirm", "tenant": "auditco", "lo": 1,
                          "corr": "ac-back"})
    s.submit({"kind": "confirm", "tenant": "auditco", "lo": 2, "corr": "ac2"})
    assert backward["code"] == "audit-order"
    ledger = _ledger(s, path, "audit-strict-order")
    s.close()
    return ledger


SCENARIOS = {
    "applicant-crash": applicant_crash,
    "applicant-crash-before-commit": applicant_crash_before_commit,
    "proxy-duplicate": proxy_duplicate,
    "late-return": late_return,
    "audit-strict-order": audit_strict_order,
}
