"""Durability, recovery and the "acknowledgement lost" window."""

import pytest

from numbering.durable import CommitFailed, DurableService
from numbering.journal import Journal
from numbering.service import AUD, ORD, Refused, Tenant


TENANTS = [Tenant("acme", ORD), Tenant("auditco", AUD)]


def svc(tmp_path, name="journal.log", fsync=True):
    return DurableService.open(TENANTS, str(tmp_path / name), fsync=fsync)


def crash_after_commit(svc, event):
    """Simulate: commit reached disk, caller never saw the reply."""
    svc.submit(event)
    return svc


# -- durability ------------------------------------------------------------
def test_every_acknowledged_change_is_replayable(tmp_path):
    s = svc(tmp_path)
    s.submit({"kind": "reserve", "tenant": "acme", "count": 4, "corr": "r1"})
    s.submit({"kind": "confirm", "tenant": "acme", "lo": 1, "hi": 2, "corr": "c1"})
    s.close()

    r = DurableService.recover(TENANTS, str(tmp_path / "journal.log"))
    assert r.metrics() == {"issued": 4, "skipped": 0, "cursor": 4,
                           "confirmed": 2, "gaps": 2,
                           "leases": 1, "gaps_detail": 2, "audit_high": {}}
    assert {g["number"] for g in r.gaps()} == {3, 4}


def test_recovery_does_not_reissue_numbers_from_a_lost_ack(tmp_path):
    s = svc(tmp_path)
    # The caller does not know whether this committed: the reply was lost,
    # but the record *did* reach disk.
    crash_after_commit(s, {"kind": "reserve", "tenant": "acme",
                           "count": 3, "corr": "attempt-7"})
    # Restart.
    r = DurableService.recover(TENANTS, str(tmp_path / "journal.log"))
    # The proxy re-submits the same correlation: it must receive the receipt,
    # not a second block.
    again = r.submit({"kind": "reserve", "tenant": "acme",
                      "count": 3, "corr": "attempt-7"})
    assert again["repeated"] is True
    assert (again["lo"], again["hi"]) == (1, 3)
    assert r.metrics()["issued"] == 3
    # A fresh reservation continues at 4; the empty commited block is a gap
    # (not reused), never a second allocation of 1..3.
    r.submit({"kind": "reserve", "tenant": "acme", "count": 1, "corr": "r2"})
    assert r.leases()[-1].lo == 4


def test_lost_before_commit_is_simply_not_there(tmp_path):
    """The other side of the window: a crash before the append."""
    s = svc(tmp_path)
    s.submit({"kind": "reserve", "tenant": "acme", "count": 2, "corr": "r1"})
    s.close()
    # Simulate the crashed attempt by corrupting away its record: keep only
    # the first line, i.e. the state before the failed attempt.
    path = str(tmp_path / "journal.log")
    with open(path, "rb") as fh:
        lines = fh.readlines()
    with open(path, "wb") as fh:
        fh.writelines(lines[:-1])
    r = DurableService.open(TENANTS, path)
    # The attempt is absent, so retrying it with the same corr is safe and
    # allocates for the first time.
    assert r.receipt("r1") is None
    out = r.submit({"kind": "reserve", "tenant": "acme", "count": 2,
                    "corr": "r1"})
    assert out.get("repeated") is None
    assert (out["lo"], out["hi"]) == (1, 2)
    assert r.receipt("r1").seq == 1


def test_torn_tail_is_ignored_not_applied(tmp_path):
    s = svc(tmp_path)
    s.submit({"kind": "reserve", "tenant": "acme", "count": 2, "corr": "r1"})
    s.submit({"kind": "reserve", "tenant": "acme", "count": 2, "corr": "r2"})
    s.close()
    path = str(tmp_path / "journal.log")
    with open(path, "ab") as fh:        # a half-written record
        fh.write(b"3|deadbeef|{\"kind\":\"reserve\",\"tenant\":\"acme\",\"co")
    r = DurableService.open(TENANTS, path)
    assert r.torn_bytes > 0
    assert r.metrics()["issued"] == 4       # only the two whole records
    assert r.receipt("r2") is not None
    # Operator repairs the tail; the service can keep committing.
    dropped = r.repair_journal()
    assert dropped > 0
    r.submit({"kind": "reserve", "tenant": "acme", "count": 1, "corr": "r3"})
    assert r.metrics()["issued"] == 5


def test_acknowledged_data_survives_reopen_with_fsync(tmp_path):
    """A reopened journal sees exactly what was appended, byte for byte."""
    path = str(tmp_path / "journal.log")
    j = Journal(path)
    for i in range(10):
        j.append({"kind": "reserve", "tenant": "acme", "count": 1, "corr": f"c{i}"})
    j.close()
    records, torn = Journal(path).replay()
    assert torn == 0
    assert [r["corr"] for r in records] == [f"c{i}" for i in range(10)]
    assert j.seq == 10
    assert Journal(path).load()[1] == 0


# -- proxy duplicate submission --------------------------------------------
def test_proxy_retries_the_same_submission_many_times(tmp_path):
    s = svc(tmp_path)
    event = {"kind": "reserve", "tenant": "acme", "count": 5, "corr": "px-1"}
    s.submit(event)
    for _ in range(4):
        out = s.submit(event)
        assert out["repeated"] is True
        assert (out["lo"], out["hi"]) == (1, 5)
    assert s.metrics()["issued"] == 5


def test_two_different_attempts_from_the_same_caller_are_distinct(tmp_path):
    s = svc(tmp_path)
    first = s.submit({"kind": "reserve", "tenant": "acme", "count": 2,
                      "corr": "a"})
    second = s.submit({"kind": "reserve", "tenant": "acme", "count": 2,
                       "corr": "b"})
    assert (first["lo"], first["hi"]) == (1, 2)
    assert (second["lo"], second["hi"]) == (3, 4)


# -- poison on journal failure --------------------------------------------
class ExplodingJournal(Journal):
    fail = False

    def append(self, payload):
        if self.fail:
            raise OSError("disk full")
        return super().append(payload)


def test_journal_failure_poisons_instead_of_lying(tmp_path):
    j = ExplodingJournal(str(tmp_path / "journal.log"))
    s = DurableService(TENANTS, j)
    j.fail = True
    with pytest.raises(CommitFailed):
        s.submit({"kind": "reserve", "tenant": "acme", "count": 1, "corr": "x"})
    assert s.poisoned
    with pytest.raises(CommitFailed):
        s.submit({"kind": "reserve", "tenant": "acme", "count": 1, "corr": "y"})
    # Recovery from disk never sees the unjournaled transition.
    j.fail = False
    r = DurableService.recover(TENANTS, str(tmp_path / "journal.log"))
    assert r.metrics()["issued"] == 0


# -- audit tenant durability ----------------------------------------------
def test_audit_fence_survives_recovery(tmp_path):
    s = svc(tmp_path)
    s.submit({"kind": "reserve", "tenant": "auditco", "count": 1, "corr": "a1"})
    s.submit({"kind": "confirm", "tenant": "auditco", "lo": 1, "corr": "ac1"})
    s.submit({"kind": "reserve", "tenant": "auditco", "count": 1, "corr": "a2"})
    s.submit({"kind": "confirm", "tenant": "auditco", "lo": 2, "corr": "ac2"})
    s.close()
    r = DurableService.recover(TENANTS, str(tmp_path / "journal.log"))
    assert r.metrics()["audit_high"] == {"auditco": 2}
    # Still strictly increasing after restart.
    assert r.attempt({"kind": "confirm", "tenant": "auditco", "lo": 1}
                     )["code"] == "audit-order"


def test_replay_with_unknown_tenant_fails_loudly(tmp_path):
    s = svc(tmp_path)
    s.submit({"kind": "reserve", "tenant": "acme", "count": 1, "corr": "r"})
    s.close()
    with pytest.raises(Refused):
        DurableService.recover([Tenant("other", ORD)], str(tmp_path / "journal.log"))
