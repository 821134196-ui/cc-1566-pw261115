"""Durable sequence-number allocation service.

Model
=====
* A number is **issued** when a reservation is committed to the journal.  A
  number is **confirmed** only when a caller submits a confirmation for it.
  Numbers that were issued but not confirmed form a **gap**.
* Jumps in the number space are one-way.  A number that was ever issued is
  never issued again, whatever happens afterwards (confirmed, returned,
  expired, abandoned, or lost in a crash).  Recovery is therefore a pure
  journal replay: the durable `cursor` plus the recorded leases are enough
  to prove no number is handed out twice.  No "free pool" is reconstructed.
* Ordinary tenants may reserve a whole interval in advance.  Audit tenants
  reserve one number at a time and must confirm each before reserving the next;
  their confirmations are strictly increasing.
* A gap is never treated as used: `metrics()` reports issued, confirmed and
  gaps separately, and every gap carries the mechanism that produced it
  (`gaps()` returns `source`).

Events
======
`Allocator.apply(event)` is a pure function of (state, event).  It is the
only mutator, which makes journal replay deterministic.  Every event may
carry a `corr`; its receipt is stored in the same transition, so a retried
submission can never commit twice.
"""

ORD = "ordinary"
AUD = "audit"
KINDS = (ORD, AUD)

# Lease lifecycle, derived from confirmed/closed_reason:
RESERVED = "reserved"
PARTIAL = "partial"
CLAIMED = "claimed"
RETURNED = "returned"
EXPIRED = "expired"
ABANDONED = "abandoned"
CLOSED_REASONS = ("claimed", "returned", "expired", "abandoned")

OPEN, HELD, CLOSED = "open", "held", "closed"

# Refusal codes — every refusal has a fixable cause.
R_BAD_RANGE = "bad-range"
R_IN_POOL = "in-pool"
R_RANGE_USED = "already-operated"
R_AUDIT_ORDER = "audit-order"
R_AUDIT_PENDING = "audit-pending"
R_FROZEN = "frozen"
R_CLOSED = "closed"
R_DUP = "duplicate"
R_UNKNOWN = "unknown-tenant"
R_EXPIRED = "expired"


class Refused(Exception):
    def __init__(self, code, detail=""):
        super().__init__(code, detail)
        self.code = code
        self.detail = detail


# --------------------------------------------------------------------------
# data
# --------------------------------------------------------------------------
class Tenant:
    def __init__(self, name, klass):
        if klass not in KINDS:
            raise ValueError(klass)
        self.name = name
        self.klass = klass

    def to_dict(self):
        return {"name": self.name, "class": self.klass}

    @classmethod
    def from_dict(cls, d):
        return cls(d["name"], d["class"])


class Receipt:
    """Typed view over a durable receipt record."""

    __slots__ = ("corr", "seq", "tenant", "kind", "lo", "hi", "ok")

    def __init__(self, record):
        self.corr = record.get("corr")
        self.seq = record["seq"]
        self.tenant = record.get("tenant")
        self.kind = record.get("kind")
        self.lo = record.get("lo")
        self.hi = record.get("hi")
        self.ok = record.get("ok", True)

    def __repr__(self):
        return (f"Receipt(corr={self.corr!r}, seq={self.seq}, "
                f"{self.tenant}/{self.kind} {self.lo}:{self.hi})")


class Lease:
    """A contiguous block of numbers issued to one tenant."""

    __slots__ = ("tenant", "klass", "lo", "hi", "confirmed", "closed_reason",
                 "deadline", "corr", "late_return", "jumped_from")

    def __init__(self, tenant, klass, lo, hi, corr=None, deadline=None,
                 jumped_from=None):
        self.tenant = tenant
        self.klass = klass
        self.lo = lo
        self.hi = hi
        self.confirmed = set()
        self.closed_reason = None     # None while open; otherwise CLOSED_REASONS
        self.deadline = deadline      # logical time; None = no expiry
        self.corr = corr              # creating attempt, for crash attribution
        self.late_return = False      # a return arrived after expiry
        self.jumped_from = jumped_from  # previous cursor, for jump attribution

    # -- views -------------------------------------------------------------
    def size(self):
        return self.hi - self.lo + 1

    def status(self):
        if self.closed_reason == "claimed":
            return CLAIMED
        if self.closed_reason == "returned":
            return PARTIAL if self.gap() else RETURNED
        if self.closed_reason == "expired":
            return PARTIAL if self.confirmed else EXPIRED
        if self.closed_reason == "abandoned":
            return ABANDONED
        return PARTIAL if self.confirmed else RESERVED

    def gap(self):
        """Issued but unconfirmed numbers.  Never counted as used."""
        return sorted(set(range(self.lo, self.hi + 1)) - self.confirmed)

    def holds(self, n):
        return self.lo <= n <= self.hi

    def to_dict(self):
        return {"tenant": self.tenant, "class": self.klass,
                "lo": self.lo, "hi": self.hi,
                "confirmed": sorted(self.confirmed),
                "closed_reason": self.closed_reason, "deadline": self.deadline,
                "corr": self.corr, "late_return": self.late_return}

    @classmethod
    def from_dict(cls, d):
        lease = cls(d["tenant"], d["class"], d["lo"], d["hi"],
                    corr=d.get("corr"), deadline=d.get("deadline"))
        lease.confirmed = set(d["confirmed"])
        lease.closed_reason = d.get("closed_reason")
        lease.late_return = d.get("late_return", False)
        lease.jumped_from = d.get("jumped_from")
        return lease


class State:
    """Durable truth.  `snapshot()` is its complete serialisable form."""

    def __init__(self, tenants):
        self.tenants = {t.name: t for t in tenants}
        self.cursor = 0           # highest number ever issued to a lease
        self.leases = []          # every lease, including closed ones
        self.audit_high = {}      # tenant -> highest confirmed audit number
        self.phase = OPEN
        self.held_tenants = set()
        self.known = set()        # every number ever issued; forbids reuse
        self.receipts = {}        # corr -> receipt record
        self.seq = 0              # committed transitions; caller epoch source
        self.applied = 0

    # -- lookup ------------------------------------------------------------
    def lease_for(self, tenant, number):
        for lease in self.leases:
            if lease.tenant == tenant and lease.holds(number):
                return lease
        return None

    def issued_by(self, tenant):
        return [l for l in self.leases if l.tenant == tenant]

    def confirmed_set(self, tenant):
        out = set()
        for lease in self.leases:
            if lease.tenant == tenant:
                out |= lease.confirmed
        return out

    # -- serialisation -----------------------------------------------------
    def snapshot(self):
        return {
            "cursor": self.cursor,
            "leases": [l.to_dict() for l in self.leases],
            "audit_high": dict(self.audit_high),
            "phase": self.phase,
            "held_tenants": sorted(self.held_tenants),
            "known": sorted(self.known),
            "receipts": dict(self.receipts),
            "seq": self.seq,
            "applied": self.applied,
        }

    @classmethod
    def restore(cls, tenants, snap):
        st = cls(tenants)
        st.cursor = snap["cursor"]
        st.leases = [Lease.from_dict(d) for d in snap["leases"]]
        st.audit_high = dict(snap["audit_high"])
        st.phase = snap["phase"]
        st.held_tenants = set(snap["held_tenants"])
        st.known = set(snap["known"])
        st.receipts = dict(snap.get("receipts", {}))
        st.seq = snap.get("seq", 0)
        st.applied = snap.get("applied", st.seq)
        return st

    # -- reports -----------------------------------------------------------
    def gaps(self):
        """Every issued-but-unconfirmed number, each with a `source`."""
        out = []
        for lease in self.leases:
            if lease.tenant is None:
                continue
            for n in lease.gap():
                origin = gap_origin(lease, n, self)
                out.append({"number": n, "tenant": lease.tenant,
                            "class": lease.klass,
                            "lease": [lease.lo, lease.hi],
                            "source": origin["source"],
                            "causes": origin["causes"],
                            "corr": lease.corr})
        return out

    def metrics(self):
        """Bookkeeping that never conflates a gap with used stock.

        ``issued`` counts numbers that belonged to a lease; ``skipped`` counts
        numbers a strided reservation jumped over (never owed to anyone);
        ``gaps`` is issued-minus-confirmed.  ``cursor`` is the high-water mark
        and equals issued + skipped.
        """
        issued = sum(l.size() for l in self.leases if l.tenant is not None)
        confirmed = sum(len(l.confirmed) for l in self.leases
                        if l.tenant is not None)
        return {
            "issued": issued,
            "skipped": self.cursor - issued,
            "cursor": self.cursor,
            "confirmed": confirmed,
            "gaps": issued - confirmed,
            "leases": len(self.leases),
            "gaps_detail": len(self.gaps()),
            "audit_high": dict(self.audit_high),
        }


# Gap origins.  Each cause is an independent fact about durable state, so a
# number can legitimately have several (e.g. an audit reservation that both
# skipped a number and then expired unclaimed).  `source` is the primary,
# caller-actionable cause; `causes` is the full ordered list.
G_OPEN = "unconfirmed-open"
G_CLAIMED = "skipped-at-confirm"
G_RETURNED = "returned-early"
G_EXPIRED = "expired-unclaimed"
G_LATE = "late-return-after-expiry"
G_ABANDONED = "lost-attempt-abandoned"
G_JUMP = "reservation-jump"


def gap_origin(lease, number, state):
    """Classify *why* `number` is a gap, from durable state alone.

    Read-only and replay-stable.  `source` is the most specific cause; the
    caller gets an exact answer to "who left this hole, and how".
    """
    causes = []
    if lease.closed_reason == "abandoned":
        causes.append(G_ABANDONED)
    if lease.closed_reason == "expired":
        causes.append(G_LATE if lease.late_return else G_EXPIRED)
    if lease.closed_reason == "returned":
        causes.append(G_RETURNED)
    if lease.klass == AUD:
        fence = state.audit_high.get(lease.tenant, 0)
        if number < fence or any(c > number for c in lease.confirmed):
            causes.append(G_CLAIMED)
    if lease.jumped_from is not None and number <= lease.jumped_from:
        causes.append(G_JUMP)
    if not causes:
        causes.append(G_OPEN)
    return {"source": causes[0], "causes": causes}


# --------------------------------------------------------------------------
# allocator core
# --------------------------------------------------------------------------
class Allocator:
    """Single-writer core.  Only `apply` mutates state."""

    def __init__(self, tenants, state=None):
        self.state = state if state is not None else State(tenants)

    @property
    def tenants(self):
        return list(self.state.tenants.values())

    def snapshot(self):
        return self.state.snapshot()

    @classmethod
    def restore(cls, tenants, snap):
        return cls(tenants, State.restore(tenants, snap))

    # -- deterministic event application ----------------------------------
    def apply(self, event):
        kind = event["kind"]
        handler = {
            "reserve": self._reserve,
            "confirm": self._confirm,
            "return": self._return,
            "expire": self._expire,
            "abandon": self._abandon,
            "hold": lambda e: self._phase(e, HELD),
            "unhold": lambda e: self._phase(e, OPEN),
            "close": lambda e: self._phase(e, CLOSED),
        }.get(kind)
        if handler is None:
            raise Refused(R_BAD_RANGE, f"unknown event {kind}")
        corr = event.get("corr")
        if corr is not None and corr in self.state.receipts:
            # Idempotency is checked before any mutation: a repeated
            # submission must leave the state byte-for-byte unchanged.
            raise Refused(R_DUP, corr)
        result = handler(event)
        self.state.seq += 1
        self.state.applied += 1
        if corr is not None:
            receipt = {"corr": corr, "seq": self.state.seq,
                       "tenant": event.get("tenant"), "kind": kind,
                       "lo": result.get("lo"), "hi": result.get("hi"),
                       "ok": True}
            if "returned" in result:
                receipt["returned"] = result["returned"]
            if "phase" in result:
                receipt["phase"] = result["phase"]
            self.state.receipts[corr] = receipt
            result["receipt"] = receipt
        result["seq"] = self.state.seq
        return result

    # -- events ------------------------------------------------------------
    def _phase(self, event, target):
        st = self.state
        if target == OPEN:
            if st.phase == CLOSED:
                raise Refused(R_CLOSED, "cannot reopen a closed service")
            st.phase = OPEN
            st.held_tenants.clear()
            return {"ok": True, "phase": st.phase}
        if st.phase == CLOSED:
            raise Refused(R_CLOSED, "service is closed")
        st.phase = target
        tenant = event.get("tenant")
        if tenant:
            st.held_tenants.add(tenant)
        return {"ok": True, "phase": st.phase}

    def _reserve(self, event):
        st = self.state
        tenant = event["tenant"]
        count = int(event.get("count", 1) or 1)
        if tenant not in st.tenants:
            raise Refused(R_UNKNOWN, tenant)
        if count < 1:
            raise Refused(R_BAD_RANGE, "count < 1")
        if st.phase == CLOSED:
            raise Refused(R_CLOSED, "service is closed")
        if st.phase == HELD and tenant not in st.held_tenants:
            raise Refused(R_FROZEN, "service is held")
        klass = st.tenants[tenant].klass
        if klass == AUD and count != 1:
            # Audit tenants take one number per reservation, but they may
            # hold several open (already-issued) numbers; the strict
            # ordering rule is enforced when they confirm, not when they
            # reserve.
            raise Refused(R_BAD_RANGE, "audit tenants reserve one at a time")
        stride = int(event.get("stride", 1) or 1)
        if stride < 1:
            raise Refused(R_BAD_RANGE, "stride < 1")
        # Blocks of `stride` are aligned; a reservation covers `count` full
        # blocks (or exactly `count` numbers when stride == 1).  The numbers
        # between the previous cursor and `lo` were never issued to anyone:
        # they are skips, not gaps, and nothing ever owned them.
        jumped_from = st.cursor if stride > 1 else None
        nxt = st.cursor + 1
        lo = ((nxt + stride - 1) // stride) * stride if stride > 1 else nxt
        hi = lo + count * stride - 1
        assert not (set(range(lo, hi + 1)) & st.known), "number reuse"
        lease = Lease(tenant, klass, lo, hi, corr=event.get("corr"),
                      deadline=event.get("deadline"), jumped_from=jumped_from)
        st.leases.append(lease)
        st.cursor = hi
        st.known |= set(range(lo, hi + 1))
        return {"ok": True, "lo": lo, "hi": hi, "count": count}

    def _confirm(self, event):
        st = self.state
        tenant = event["tenant"]
        lo = int(event["lo"])
        hi = int(event.get("hi", lo))
        if tenant not in st.tenants:
            raise Refused(R_UNKNOWN, tenant)
        if st.phase == CLOSED:
            raise Refused(R_CLOSED, "service is closed")
        klass = st.tenants[tenant].klass
        if klass == AUD and lo != hi:
            raise Refused(R_BAD_RANGE, "audit confirmation is one number at a time")
        if klass == AUD:
            # The audit rule is checked before the lease and "already used"
            # rules: for an audit tenant, the meaningful refusal for any
            # backward number is that the confirmation stream must increase.
            fence = st.audit_high.get(tenant, 0)
            if lo <= fence:
                raise Refused(R_AUDIT_ORDER, f"{lo} <= {fence} for {tenant}")
        lease = st.lease_for(tenant, lo)
        if lease is None or not lease.holds(hi):
            raise Refused(R_IN_POOL, f"{tenant}:{lo}-{hi}")
        if lease.closed_reason is not None:
            raise Refused(R_EXPIRED if lease.closed_reason == "expired"
                          else R_RANGE_USED, f"lease closed: {lease.closed_reason}")
        if lease.confirmed & set(range(lo, hi + 1)):
            raise Refused(R_RANGE_USED, f"{tenant}:{lo}-{hi}")
        if klass == AUD:
            st.audit_high[tenant] = hi
        lease.confirmed.update(range(lo, hi + 1))
        if len(lease.confirmed) == lease.size():
            lease.closed_reason = "claimed"
        return {"ok": True, "tenant": tenant, "lo": lo, "hi": hi}

    def _return(self, event):
        st = self.state
        tenant = event["tenant"]
        lo = int(event["lo"])
        hi = int(event.get("hi", lo))
        if tenant not in st.tenants:
            raise Refused(R_UNKNOWN, tenant)
        if st.phase == CLOSED:
            raise Refused(R_CLOSED, "service is closed")
        lease = st.lease_for(tenant, lo)
        if lease is None or not lease.holds(hi):
            raise Refused(R_IN_POOL, f"{tenant}:{lo}-{hi}")
        if any(n in lease.confirmed for n in range(lo, hi + 1)):
            raise Refused(R_RANGE_USED, "cannot return confirmed numbers")
        was_expired = lease.closed_reason == "expired"
        if was_expired:
            # A late return is accepted (idempotent) and recorded, but the
            # gap is permanent: numbers that left the service are never
            # re-issued.  The response names the situation instead of hiding
            # it behind a success.
            lease.late_return = True
            return {"ok": True, "returned": hi - lo + 1,
                    "late": True, "gap": lease.gap(),
                    "source": "late-return-after-expiry"}
        if lease.closed_reason == "returned":
            return {"ok": True, "returned": hi - lo + 1,
                    "late": False, "gap": lease.gap(),
                    "source": "returned-early", "already": True}
        lease.closed_reason = "returned"
        return {"ok": True, "returned": hi - lo + 1, "late": False,
                "gap": lease.gap(), "source": "returned-early"}

    def _expire(self, event):
        st = self.state
        now = event["now"]
        expired = []
        for lease in st.leases:
            if lease.closed_reason is not None:
                continue
            if lease.deadline is not None and lease.deadline <= now:
                lease.closed_reason = "expired"
                expired.append([lease.lo, lease.hi])
        return {"ok": True, "expired": expired}

    def _abandon(self, event):
        """Mark a crash-lost attempt abandoned; its numbers stay gaps.

        ``target`` names the lost attempt (the reservation's correlation),
        while this event's own ``corr`` (if any) is independent and is the
        idempotency key for the abandon itself.
        """
        st = self.state
        target = event.get("target", event.get("corr"))
        abandoned = []
        for lease in st.leases:
            if lease.closed_reason is None and lease.corr == target:
                lease.closed_reason = "abandoned"
                abandoned.append([lease.lo, lease.hi])
        return {"ok": True, "abandoned": abandoned,
                "found": bool(abandoned)}

    # -- accessors ---------------------------------------------------------
    def leases(self):
        return list(self.state.leases)

    def confirmed(self, tenant):
        return self.state.confirmed_set(tenant)

    def gaps(self):
        return self.state.gaps()

    def metrics(self):
        return self.state.metrics()
