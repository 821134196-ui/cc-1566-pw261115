"""Command-line entry point: replay scenarios, compare strategies, report gaps.

Usage::

    python -m numbering replay               # all scenarios, JSON ledger
    python -m numbering replay --scenario proxy-duplicate
    python -m numbering bench --n 3000       # throughput + loss table
    python -m numbering report               # markdown report to stdout
    python -m numbering demo                 # short human-readable example
"""

import argparse
import json
import os
import tempfile

from .bench import compare, format_report
from .scenarios import SCENARIOS


def _tmpdir():
    return tempfile.mkdtemp(prefix="numbering-")


def cmd_replay(args):
    names = [args.scenario] if args.scenario else list(SCENARIOS)
    out = []
    for name in names:
        if name not in SCENARIOS:
            raise SystemExit(f"unknown scenario: {name} (choose from "
                             f"{', '.join(SCENARIOS)})")
        path = os.path.join(_tmpdir(), f"{name}.log")
        ledger = SCENARIOS[name](path)
        ledger["scenario"] = name
        out.append(ledger)
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


def cmd_bench(args):
    result = compare(n=args.n)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(format_report(result))
    return 0


def cmd_report(args):
    result = compare(n=args.n)
    print("# Sequence-number service report\n")
    print("## Strategy comparison\n")
    print(format_report(result))
    print("\n## Scenario ledgers\n")
    rows = ["| scenario | records | issued | confirmed | gaps | gap sources |",
            "|---|---|---|---|---|---|"]
    ledgers = []
    for name in SCENARIOS:
        path = os.path.join(_tmpdir(), f"{name}.log")
        ledger = SCENARIOS[name](path)
        ledger["scenario"] = name
        ledgers.append(ledger)
        sources = sorted({g["source"] for g in ledger["gaps"]})
        m = ledger["metrics"]
        rows.append(f"| {name} | {ledger['journal_records']} | {m['issued']} | "
                    f"{m['confirmed']} | {m['gaps']} | "
                    f"{', '.join(sources) or '-'} |")
    print("\n".join(rows))
    if args.json:
        print("\n```json")
        print(json.dumps(ledgers, indent=2, sort_keys=True))
        print("```")
    return 0


def cmd_demo(args):
    path = os.path.join(_tmpdir(), "demo.log")
    ledger = SCENARIOS["applicant-crash"](path)
    print("Applicant crashed after the record reached disk.")
    print(json.dumps(ledger, indent=2, sort_keys=True))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="numbering")
    sub = parser.add_subparsers(dest="command", required=True)

    p_replay = sub.add_parser("replay", help="replay crash/duplicate/late-return scenarios")
    p_replay.add_argument("--scenario", default=None)
    p_replay.set_defaults(func=cmd_replay)

    p_bench = sub.add_parser("bench", help="throughput and loss-range comparison")
    p_bench.add_argument("--n", type=int, default=3000)
    p_bench.add_argument("--json", action="store_true")
    p_bench.set_defaults(func=cmd_bench)

    p_report = sub.add_parser("report", help="full markdown report")
    p_report.add_argument("--n", type=int, default=3000)
    p_report.add_argument("--json", action="store_true")
    p_report.set_defaults(func=cmd_report)

    p_demo = sub.add_parser("demo", help="single crash ledger")
    p_demo.set_defaults(func=cmd_demo)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
