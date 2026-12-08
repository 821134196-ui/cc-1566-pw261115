"""Invariants of the allocator core: never reuse, never conflate gap with used."""

import pytest

from numbering.service import (Allocator, AUD, ORD, Refused, Tenant,
                               CLAIMED, PARTIAL, RESERVED)


def make(*, audit=("aud",), ordinary=("acme", "beta")):
    tenants = ([Tenant(n, ORD) for n in ordinary] +
               [Tenant(n, AUD) for n in audit])
    return Allocator(tenants)


def ok(alloc, **ev):
    return alloc.apply({"kind": ev.pop("kind"), **ev})


def refused(alloc, code, **ev):
    with pytest.raises(Refused) as info:
        alloc.apply({"kind": ev.pop("kind"), **ev})
    assert info.value.code == code
    return info.value


# -- basic flow ------------------------------------------------------------
def test_ordinary_batch_reserve_then_partial_confirm():
    a = make()
    r = ok(a, kind="reserve", tenant="acme", count=5)
    assert (r["lo"], r["hi"]) == (1, 5)
    ok(a, kind="confirm", tenant="acme", lo=1, hi=3)
    gaps = a.gaps()
    assert [g["number"] for g in gaps] == [4, 5]
    assert {g["source"] for g in gaps} == {"unconfirmed-open"}
    m = a.metrics()
    assert (m["issued"], m["confirmed"], m["gaps"]) == (5, 3, 2)


def test_gap_is_not_counted_as_used_but_is_not_reissued():
    a = make()
    ok(a, kind="reserve", tenant="acme", count=2)       # 1..2
    ok(a, kind="reserve", tenant="beta", count=2)       # 3..4
    assert a.confirmed("acme") == set()
    # beta's numbers are disjoint from the unconfirmed acme numbers.
    assert a.confirmed("beta") == set()
    ok(a, kind="confirm", tenant="beta", lo=3, hi=4)
    gaps = {g["number"]: g for g in a.gaps()}
    assert set(gaps) == {1, 2}
    assert a.confirmed("beta") == {3, 4}
    # acme's gap is reported as a gap, never as claimed.
    assert gaps[1]["source"] == "unconfirmed-open"


def test_numbers_are_never_reused_after_return():
    a = make()
    ok(a, kind="reserve", tenant="acme", count=3)
    ok(a, kind="return", tenant="acme", lo=1, hi=3)
    ok(a, kind="reserve", tenant="beta", count=2)
    assert a.leases()[-1].lo == 4          # cursor moved past returned block
    # returning the same block again is accepted but changes nothing
    again = ok(a, kind="return", tenant="acme", lo=1, hi=3)
    assert again["already"] is True


def test_status_lifecycle():
    a = make()
    ok(a, kind="reserve", tenant="acme", count=2)
    assert a.leases()[0].status() == RESERVED
    ok(a, kind="confirm", tenant="acme", lo=1)
    assert a.leases()[0].status() == PARTIAL
    ok(a, kind="confirm", tenant="acme", lo=2)
    assert a.leases()[0].status() == CLAIMED
    ok(a, kind="reserve", tenant="beta", count=2)
    ok(a, kind="confirm", tenant="beta", lo=3)
    ok(a, kind="return", tenant="beta", lo=4)
    assert a.leases()[1].status() == PARTIAL


# -- audit tenant ----------------------------------------------------------
def test_audit_reservations_are_one_at_a_time():
    a = make()
    refused(a, "bad-range", kind="reserve", tenant="aud", count=2)
    ok(a, kind="reserve", tenant="aud", count=1)   # #1
    ok(a, kind="reserve", tenant="aud", count=1)   # #2 may be held open
    ok(a, kind="confirm", tenant="aud", lo=1)
    ok(a, kind="confirm", tenant="aud", lo=2)


def test_audit_confirmations_strictly_increase():
    a = make()
    ok(a, kind="reserve", tenant="aud", count=1)   # #1
    ok(a, kind="confirm", tenant="aud", lo=1)
    ok(a, kind="reserve", tenant="aud", count=1)   # #2
    ok(a, kind="reserve", tenant="aud", count=1)   # #3
    ok(a, kind="confirm", tenant="aud", lo=3)
    # Going back to an already-confirmed audit number is refused: the
    # confirmation stream must be strictly increasing.
    refused(a, "audit-order", kind="confirm", tenant="aud", lo=2)


def test_audit_skip_produces_explicit_gap_source():
    a = make()
    ok(a, kind="reserve", tenant="aud", count=1)   # #1
    ok(a, kind="reserve", tenant="aud", count=1)   # #2
    ok(a, kind="confirm", tenant="aud", lo=2)
    gaps = {g["number"]: g for g in a.gaps()}
    assert gaps[1]["source"] == "skipped-at-confirm"


def test_audit_batch_confirm_refused():
    a = make()
    ok(a, kind="reserve", tenant="aud", count=1)
    refused(a, "bad-range", kind="confirm", tenant="aud", lo=1, hi=2)


# -- refusal surface -------------------------------------------------------
def test_confirming_outside_lease_is_refused():
    a = make()
    ok(a, kind="reserve", tenant="acme", count=2)
    refused(a, "in-pool", kind="confirm", tenant="beta", lo=1)
    refused(a, "in-pool", kind="confirm", tenant="acme", lo=5)


def test_return_of_confirmed_numbers_refused():
    a = make()
    ok(a, kind="reserve", tenant="acme", count=3)
    ok(a, kind="confirm", tenant="acme", lo=2)
    refused(a, "already-operated", kind="return", tenant="acme", lo=2, hi=3)


# -- freeze / close --------------------------------------------------------
def test_hold_freezes_reservations_but_allows_confirm():
    a = make()
    ok(a, kind="reserve", tenant="acme", count=2)
    ok(a, kind="hold", tenant="aud")
    refused(a, "frozen", kind="reserve", tenant="acme", count=1)
    ok(a, kind="confirm", tenant="acme", lo=1)   # in-flight confirm survives
    ok(a, kind="unhold")
    ok(a, kind="reserve", tenant="acme", count=1)


def test_close_is_terminal():
    a = make()
    ok(a, kind="close")
    for ev in ({"kind": "reserve", "tenant": "acme", "count": 1},
               {"kind": "confirm", "tenant": "acme", "lo": 1},
               {"kind": "unhold"}):
        with __import__("pytest").raises(Refused):
            a.apply(ev)


# -- expiry and late return ------------------------------------------------
def test_expired_numbers_are_a_permanent_gap_not_free_stock():
    a = make()
    ok(a, kind="reserve", tenant="acme", count=4, deadline=10, corr="r")
    ok(a, kind="confirm", tenant="acme", lo=1, hi=2)
    ok(a, kind="expire", now=10)
    ok(a, kind="reserve", tenant="beta", count=2)
    assert a.leases()[-1].lo == 5          # expired numbers were not recycled
    gaps = [g for g in a.gaps() if g["tenant"] == "acme"]
    assert {g["number"] for g in gaps} == {3, 4}
    assert {g["source"] for g in gaps} == {"expired-unclaimed"}
    # confirmations on the expired lease are refused
    with __import__("pytest").raises(Refused):
        a.apply({"kind": "confirm", "tenant": "acme", "lo": 3})


def test_late_return_after_expiry_is_recorded_not_hidden():
    a = make()
    ok(a, kind="reserve", tenant="acme", count=3, deadline=5)
    ok(a, kind="expire", now=5)
    late = ok(a, kind="return", tenant="acme", lo=1, hi=3)
    assert late["late"] is True
    assert late["source"] == "late-return-after-expiry"
    gaps = a.gaps()
    assert {g["source"] for g in gaps} == {"late-return-after-expiry"}


def test_expiry_is_idempotent():
    a = make()
    ok(a, kind="reserve", tenant="acme", count=2, deadline=5)
    first = ok(a, kind="expire", now=5)
    assert first["expired"] == [[1, 2]]
    second = ok(a, kind="expire", now=9)
    assert second["expired"] == []


# -- abandoned attempt -----------------------------------------------------
def test_abandoned_attempt_keeps_its_numbers_as_gap():
    a = make()
    ok(a, kind="reserve", tenant="acme", count=3, corr="lost-1")
    ok(a, kind="confirm", tenant="acme", lo=1)
    ok(a, kind="abandon", target="lost-1", corr="x1")
    result = ok(a, kind="abandon", target="never-happened", corr="x2")
    assert result["found"] is False
    gaps = {g["number"] for g in a.gaps()}
    assert gaps == {2, 3}
    assert all(g["source"] == "lost-attempt-abandoned"
               for g in a.gaps() if g["number"] in (2, 3))


# -- receipts and replay determinism --------------------------------------
def test_replay_is_deterministic():
    a = make()
    events = [
        {"kind": "reserve", "tenant": "acme", "count": 3, "corr": "r1"},
        {"kind": "reserve", "tenant": "aud", "count": 1, "corr": "a1"},
        {"kind": "confirm", "tenant": "acme", "lo": 1, "hi": 2, "corr": "c1"},
        {"kind": "confirm", "tenant": "aud", "lo": 4, "corr": "c2"},
        {"kind": "reserve", "tenant": "beta", "count": 2, "stride": 4,
         "corr": "r2"},
        {"kind": "return", "tenant": "acme", "lo": 3, "corr": "x1"},
    ]
    for ev in events:
        a.apply(ev)
    snap = a.snapshot()
    b = Allocator.restore(a.tenants, snap)
    assert b.snapshot() == snap
    assert b.gaps() == a.gaps()
    assert b.metrics() == a.metrics()


def test_duplicate_receipt_is_refused_on_reapply():
    a = make()
    ok(a, kind="reserve", tenant="acme", count=1, corr="same")
    refused(a, "duplicate", kind="reserve", tenant="acme", count=1, corr="same")
    # Rejection happened before mutation: only one number was ever issued.
    assert a.metrics()["issued"] == 1
