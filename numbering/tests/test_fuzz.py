"""Property-style fuzz: durable state invariants across random event streams."""

import random

import pytest

from numbering.service import Allocator, AUD, ORD, Refused, Tenant


def _events(seed):
    rng = random.Random(seed)
    tenants = [Tenant("a", ORD), Tenant("b", ORD), Tenant("c", AUD)]
    a = Allocator(tenants)
    for step in range(400):
        kind = rng.choices(
            ["reserve", "confirm", "return", "hold", "unhold", "expire"],
            weights=[5, 6, 2, 1, 1, 1])[0]
        tenant = rng.choice(["a", "b", "c"])
        cursor = max(1, a.state.cursor or 1)
        if kind == "reserve":
            ev = {"kind": "reserve", "tenant": tenant,
                  "count": rng.randint(1, 5), "corr": f"r{step}",
                  "stride": rng.choice([1, 1, 1, 4])}
        elif kind == "confirm":
            ev = {"kind": "confirm", "tenant": tenant,
                  "lo": rng.randint(1, cursor)}
        elif kind == "return":
            ev = {"kind": "return", "tenant": tenant,
                  "lo": rng.randint(1, cursor)}
        elif kind == "expire":
            ev = {"kind": "expire", "now": rng.randint(1, 500)}
        else:
            ev = {"kind": kind, "tenant": tenant}
        try:
            a.apply(ev)
        except Refused:
            continue
        yield a, ev


@pytest.mark.parametrize("seed", range(10))
def test_no_number_ever_moves_between_leases(seed):
    for a, ev in _events(seed):
        owner = {}
        for lease in a.state.leases:
            for n in range(lease.lo, lease.hi + 1):
                assert n not in owner, f"number {n} in two leases after {ev}"
                owner[n] = lease
        m = a.metrics()
        assert m["issued"] == m["confirmed"] + m["gaps"]
        assert m["cursor"] == m["issued"] + m["skipped"]


@pytest.mark.parametrize("seed", range(10))
def test_snapshot_roundtrip_matches_live_state(seed):
    last = None
    for a, _ in _events(seed):
        last = a
    assert last is not None
    snap = last.snapshot()
    rebuilt = Allocator.restore(last.tenants, snap)
    assert rebuilt.snapshot() == snap
    assert rebuilt.gaps() == last.gaps()
    assert rebuilt.metrics() == last.metrics()


@pytest.mark.parametrize("seed", range(10))
def test_audit_confirm_stream_is_strictly_increasing(seed):
    confirmed_series = {}
    for a, ev in _events(seed):
        for lease in a.state.leases:
            if lease.klass != AUD:
                continue
            series = confirmed_series.setdefault(lease.tenant, [])
        if ev.get("kind") == "confirm":
            tenant = ev["tenant"]
            if a.state.tenants[tenant].klass == AUD:
                series = confirmed_series.setdefault(tenant, [])
                if ev["lo"] not in series:
                    # accepted audit confirmations must append at the high end
                    assert ev["lo"] > max(series, default=0)
                    series.append(ev["lo"])
    for tenant, series in confirmed_series.items():
        assert series == sorted(series)
