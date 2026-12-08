"""Durable service wrapper: journal-first commit and crash recovery.

Commit order is: apply to in-memory state -> append record -> fsync -> reply.
The journal is the arbiter if the process dies in that window:

* record not on disk  -> replay shows nothing; a fresh attempt is safe;
* record on disk      -> replay shows the transition and its receipt, so a
  caller re-submitting the same ``corr`` gets the stored receipt back instead
  of a second block.

Because the log append can itself fail (disk full, I/O error), a failed append
leaves memory one transition ahead of disk.  The service handles this by
**fail-stop**: it marks itself poisoned, refuses all further submissions, and
requires a restart from the journal.  A poisoned instance never replies with a
number whose commit is not durable.

The service never consults uncommitted attempt state during recovery, which is
why a crash cannot be observed as "both committed and not committed".
"""

from .journal import Journal
from .service import Allocator, Receipt, Refused

R_JOURNAL = "journal-failed"


class CommitFailed(Exception):
    """The in-memory transition happened but could not be journaled."""

    def __init__(self, cause):
        super().__init__(cause)
        self.cause = cause


class DurableService:
    def __init__(self, tenants, journal, allocator=None):
        self.journal = journal
        self.core = allocator or Allocator(tenants)
        records, torn = journal.load()
        for record in records:
            self.core.apply(record)
        self.journal.seq = self.core.state.seq
        self.torn_bytes = torn
        self.poisoned = False

    @classmethod
    def open(cls, tenants, path, fsync=True):
        return cls(tenants, Journal(path, fsync=fsync))

    @classmethod
    def recover(cls, tenants, path, fsync=True):
        """Crash recovery: reopen the same path; torn tail is not applied."""
        return cls.open(tenants, path, fsync=fsync)

    # -- maintenance -------------------------------------------------------
    def repair_journal(self):
        """Drop a torn tail after inspection; returns the dropped byte count."""
        dropped = self.journal.truncate_torn()
        # Rebuild from the truncated journal so state matches disk exactly.
        self.core = Allocator(list(self.core.state.tenants.values()))
        records, _ = self.journal.load()
        for record in records:
            self.core.apply(record)
        self.journal.seq = self.core.state.seq
        self.torn_bytes = 0
        self.poisoned = False
        return dropped

    # -- caller protocol ---------------------------------------------------
    def submit(self, event):
        """Commit once per ``corr``.  Returns the receipt dict."""
        if self.poisoned:
            raise CommitFailed("service poisoned; recover from journal")
        corr = event.get("corr")
        if corr is not None:
            stored = self.core.state.receipts.get(corr)
            if stored is not None:
                out = dict(stored)
                out["repeated"] = True      # duplicate proxy submission
                return out
        result = self.core.apply(event)
        try:
            self.journal.append(event)
        except Exception as exc:
            self.poisoned = True
            raise CommitFailed(str(exc)) from exc
        result["durable"] = True
        return result

    def attempt(self, event):
        """Like submit, but turns a refusal into a code instead of raising."""
        try:
            return {"ok": True, **self.submit(event)}
        except Refused as exc:
            return {"ok": False, "code": exc.code, "detail": exc.detail}
        except CommitFailed as exc:
            return {"ok": False, "code": R_JOURNAL, "detail": exc.cause}

    # -- observation -------------------------------------------------------
    def receipt(self, corr):
        rec = self.core.state.receipts.get(corr)
        return Receipt(rec) if rec else None

    def last_epoch(self, tenant):
        return max((r["seq"] for r in self.core.state.receipts.values()
                    if r.get("tenant") == tenant), default=0)

    def snapshot(self):
        return self.core.snapshot()

    def leases(self):
        return self.core.leases()

    def gaps(self):
        return self.core.gaps()

    def confirmed(self, tenant):
        return self.core.confirmed(tenant)

    def metrics(self):
        return self.core.metrics()

    def close(self):
        self.journal.close()
