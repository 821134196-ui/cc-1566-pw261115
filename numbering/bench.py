"""Throughput and loss-range comparison: bulk pre-reservation vs item-by-item.

Two strategies for the same ordinary-tenant load of ``n`` numbers:

``batch``
    reserve one block of ``n`` in a single journalled record, then confirm the
    whole block in a second record.  Two durable records for any ``n``.

``item``
    for every number, reserve one and confirm it (two records per number), the
    only pattern audit tenants are allowed.

Metrics per run:

* ``records`` — journal records written (the durability cost);
* ``items_per_s`` — numbers confirmed per wall-clock second;
* after a simulated crash at a given progress point and abandonment of the
  open lease: ``lost`` (numbers issued but never confirmed), ``lost_span``
  and ``lost_ratio``.

The point is not that one strategy is better.  Batch pays two records and
risks losing an unconfirmed tail up to the block size; item-by-item pays two
records per number and risks losing at most the single in-flight number.
"""

import os
import tempfile
import time

from .durable import DurableService
from .service import AUD, ORD, Tenant

TENANTS = [Tenant("acme", ORD), Tenant("auditco", AUD)]


def _fresh(path):
    return DurableService.open(TENANTS, path, fsync=False)


def _clear(path):
    if os.path.exists(path):
        os.remove(path)


def run_batch(path, n):
    """Pre-reserve n ordinary numbers, then confirm them all at once."""
    _clear(path)
    s = _fresh(path)
    start = time.perf_counter()
    r = s.submit({"kind": "reserve", "tenant": "acme", "count": n, "corr": "bulk"})
    s.submit({"kind": "confirm", "tenant": "acme", "lo": r["lo"], "hi": r["hi"],
              "corr": "bulk-confirm"})
    elapsed = time.perf_counter() - start
    metrics = s.metrics()
    records = s.journal.seq
    s.close()
    return {"records": records, "elapsed": elapsed,
            "items_per_s": n / elapsed if elapsed else float("inf"),
            "metrics": metrics}


def run_item(path, n):
    """One reserve+confirm pair per number (audit-tenant compatible)."""
    _clear(path)
    s = _fresh(path)
    start = time.perf_counter()
    for i in range(n):
        r = s.submit({"kind": "reserve", "tenant": "auditco", "count": 1,
                      "corr": f"r{i}"})
        s.submit({"kind": "confirm", "tenant": "auditco", "lo": r["lo"],
                  "corr": f"c{i}"})
    elapsed = time.perf_counter() - start
    metrics = s.metrics()
    records = s.journal.seq
    s.close()
    return {"records": records, "elapsed": elapsed,
            "items_per_s": n / elapsed if elapsed else float("inf"),
            "metrics": metrics}


def crash_loss(path, strategy, n, progress):
    """Run a strategy up to ``progress`` items, then abandon the open lease.

    ``progress`` is measured in confirmed-or-attempted items: for ``item`` it
    is a number of reserve+confirm pairs; for ``batch`` it is the fraction of
    the block the caller had confirmed before the crash (0..n).
    """
    _clear(path)
    s = _fresh(path)
    if strategy == "batch":
        r = s.submit({"kind": "reserve", "tenant": "acme", "count": n,
                      "corr": "bulk"})
        confirmed = max(0, min(n, int(progress)))
        if confirmed:
            s.submit({"kind": "confirm", "tenant": "acme",
                      "lo": r["lo"], "hi": r["lo"] + confirmed - 1,
                      "corr": "bulk-partial"})
        open_corr = "bulk"
    elif strategy == "item":
        confirmed = max(0, min(n, int(progress)))
        for i in range(confirmed):
            rr = s.submit({"kind": "reserve", "tenant": "auditco", "count": 1,
                           "corr": f"r{i}"})
            s.submit({"kind": "confirm", "tenant": "auditco", "lo": rr["lo"],
                      "corr": f"c{i}"})
        # One extra reservation in flight, never confirmed: the crash window.
        if confirmed < n:
            rr = s.submit({"kind": "reserve", "tenant": "auditco", "count": 1,
                           "corr": f"r{confirmed}"})
            open_corr = f"r{confirmed}"
        else:
            open_corr = None
    else:
        raise ValueError(strategy)

    if open_corr is not None:
        s.submit({"kind": "abandon", "target": open_corr,
                  "corr": f"abandon-{strategy}-{progress}"})

    gaps = s.gaps()
    lost = len(gaps)
    numbers = [g["number"] for g in gaps]
    span = (max(numbers) - min(numbers) + 1) if numbers else 0
    out = {
        "strategy": strategy,
        "n": n,
        "progress": progress,
        "confirmed": confirmed,
        "lost": lost,
        "lost_span": span,
        "lost_ratio": lost / n if n else 0,
        "sources": sorted({g["source"] for g in gaps}),
        "records": s.journal.seq,
    }
    s.close()
    return out


def compare(n=2000, crash_points=(0.0, 0.25, 0.5, 0.75, 0.99)):
    """Return throughput rows and loss rows for both strategies."""
    tmp = tempfile.mkdtemp(prefix="numbering-bench-")
    throughput = []
    for name, fn in (("batch", run_batch), ("item", run_item)):
        path = os.path.join(tmp, f"{name}.log")
        out = fn(path, n)
        throughput.append({
            "strategy": name,
            "n": n,
            "records": out["records"],
            "records_per_item": out["records"] / n,
            "elapsed_s": out["elapsed"],
            "items_per_s": out["items_per_s"],
            "confirmed": out["metrics"]["confirmed"],
            "gaps": out["metrics"]["gaps"],
        })
    loss = []
    for name in ("batch", "item"):
        for point in crash_points:
            loss.append(crash_loss(os.path.join(tmp, f"crash-{name}-{point}.log"),
                                   name, n, int(point * n)))
    return {"throughput": throughput, "loss": loss}


def format_report(result):
    rows = ["Strategy throughput (fsync off, single process):", ""]
    rows.append("| strategy | n | records | records/item | elapsed_s | items/s |")
    rows.append("|---|---|---|---|---|---|")
    for r in result["throughput"]:
        rows.append(f"| {r['strategy']} | {r['n']} | {r['records']} | "
                    f"{r['records_per_item']:.3f} | {r['elapsed_s']:.4f} | "
                    f"{r['items_per_s']:.1f} |")
    rows += ["", "Crash-and-abandon loss range:", "",
             "| strategy | progress | confirmed | lost | span | lost ratio | sources |",
             "|---|---|---|---|---|---|---|"]
    for r in result["loss"]:
        rows.append(f"| {r['strategy']} | {r['progress']} | {r['confirmed']} | "
                    f"{r['lost']} | {r['lost_span']} | {r['lost_ratio']:.2%} | "
                    f"{', '.join(r['sources'])} |")
    return "\n".join(rows)
