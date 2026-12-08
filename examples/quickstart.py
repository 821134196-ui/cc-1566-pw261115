"""Minimal end-to-end example: two tenants, a crash, a duplicate, a late return."""

import os
import tempfile

from numbering.durable import DurableService
from numbering.service import AUD, ORD, Tenant

TENANTS = [Tenant("acme", ORD), Tenant("auditco", AUD)]


def main():
    path = os.path.join(tempfile.mkdtemp(prefix="numbering-example-"), "journal.log")

    svc = DurableService.open(TENANTS, path)

    # Ordinary tenant pre-claims a block of five, confirms the first two.
    block = svc.submit({"kind": "reserve", "tenant": "acme", "count": 5,
                        "corr": "acme-batch"})
    print("acme reserved", (block["lo"], block["hi"]))
    svc.submit({"kind": "confirm", "tenant": "acme", "lo": 1, "hi": 2,
                "corr": "acme-confirm-1"})

    # Audit tenant: one number per reservation, strictly increasing confirms.
    a1 = svc.submit({"kind": "reserve", "tenant": "auditco", "count": 1,
                     "corr": "audit-1"})
    svc.submit({"kind": "confirm", "tenant": "auditco", "lo": a1["lo"],
                "corr": "audit-confirm-1"})
    backward = svc.attempt({"kind": "confirm", "tenant": "auditco", "lo": a1["lo"],
                            "corr": "audit-backward"})
    print("backward audit confirm refused:", backward["code"])

    # The proxy sends the same batch request again; it gets the receipt.
    duplicate = svc.submit({"kind": "reserve", "tenant": "acme", "count": 5,
                            "corr": "acme-batch"})
    print("duplicate submission repeated:", duplicate["repeated"],
          "-> same block", (duplicate["lo"], duplicate["hi"]))

    # A lease expires and the caller returns it late; the return is recorded
    # as late but the numbers stay gaps forever.
    expiring = svc.submit({"kind": "reserve", "tenant": "acme", "count": 4,
                           "deadline": 100, "corr": "acme-expiring"})
    svc.submit({"kind": "expire", "now": 101, "corr": "expire-1"})
    late = svc.submit({"kind": "return", "tenant": "acme",
                       "lo": expiring["lo"], "hi": expiring["hi"],
                       "corr": "return-late"})
    print("late return accepted:", late["late"], "source:", late["source"])

    svc.close()

    # Crash recovery: a fresh process replays the journal.
    recovered = DurableService.recover(TENANTS, path)
    print("recovered metrics:", recovered.metrics())
    for gap in recovered.gaps():
        print(f"  gap {gap['number']:>3}  {gap['tenant']:<8} {gap['source']}")


if __name__ == "__main__":
    main()
