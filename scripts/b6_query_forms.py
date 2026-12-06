#!/usr/bin/env python3
"""B6 gate: how many *real* queries per form the ledger has actually seen.

Why this exists (2026-12-01). B6 (reading from the new store) is gated on
"at least 30 real queries per form"; six weeks of comparison produced **two**
samples because nothing recorded what was actually asked. `mem search` now
records each question through `memory_tool.ledger.tap`; this script turns those
events into the gate's own number, per form and per source.

Read-only. Exit codes follow the repo's three-state convention:

    0  every form reached the threshold
    1  still short (the normal state until enough real queries accumulate)
    2  cannot judge (tap switched off, or a path that cannot be read)

The per-source split matters: a corpus of CLI probes would not prove the DSH
read path, and B6 needs DSH's own share visible even while the total is green.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from memory_tool.ledger import tap  # noqa: E402


def render(report: dict) -> str:
    sources = sorted(report["sources"])
    lines = [f"query tap  {report['path']}  "
             f"({report['events']} events, threshold {report['threshold']}/form)"]
    if not report.get("exists"):
        lines.append(f"  note: {report.get('note')}")
    header = f"{'form':16s}{'client':>7s}{'gap':>5s}{'dsh':>6s}{'zero':>6s}{'last':>7s}"
    header += "".join(f"{source:>8s}" for source in sources)
    header += "  gate"
    lines.append(header)
    for form, entry in report["by_form"].items():
        line = f"{form:16s}{entry['client_total']:>7d}{entry['gap']:>5d}{entry['dsh']:>6d}"
        zero = "-" if not entry.get("hits_known") else f"{entry['zero_hits']}/{entry['hits_known']}"
        last = (entry.get("last_seen_iso") or "")[5:10] or "-"
        line += f"{zero:>6s}{last:>7s}"
        line += "".join(f"{entry['by_source'].get(source, 0):>8d}" for source in sources)
        line += "  " + ("ok" if entry["satisfied"] else "short")
        lines.append(line)
    lines.append("  zero = rows with hits=0 / rows that carry a hits count "
                 "(a row without hits is evidence debt, not a zero)")
    lines.append("  pairing with compare: " + (
        "N/A（tap→compare 桥未接；不要拿两本台账的总行数相除）"
        if not report.get("pairing", {}).get("available") else "available"))
    if report["unknown_form"]:
        lines.append(f"unknown form: {report['unknown_form']} events "
                     f"(classifier unavailable; they do not count toward any form)")
    verdict = ("satisfied" if report["satisfied"]
               else f"short by {report['gap_total']} client queries")
    lines.append(f"B6 gate: {verdict}")
    lines.append("  (gate counts non-cli sources only; cli is shown but never "
                 "satisfies it)")
    lines.append("  DSH alone: " + ("satisfied" if report["dsh_satisfied"]
                                    else "short"))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threshold", type=int, default=30,
                        help="queries required per form (B6 acceptance: 30)")
    parser.add_argument("--json", action="store_true", help="machine-readable report")
    parser.add_argument("--path", help="override the tap file (fixtures, tests)")
    args = parser.parse_args(argv)
    target = tap.resolve_path(path=args.path)
    if target is None:
        print("cannot judge: the query tap is switched off (LOS_MEMORY_QUERY_TAP)",
              file=sys.stderr)
        return 2
    try:
        rows = tap.read(path=target, strict=True)
    except OSError as error:
        print(f"cannot judge: {target}: {error}", file=sys.stderr)
        return 2
    report = tap.summarize(rows, threshold=args.threshold)
    report["path"] = str(target)
    report["exists"] = target.exists()
    report["note"] = "tap file does not exist yet: no `mem search` landed here"
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render(report))
    return 0 if report["satisfied"] else 1


if __name__ == "__main__":
    sys.exit(main())
