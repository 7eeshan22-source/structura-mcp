"""Measure the scan reader on many generated scanned plans and print/save the results.

    uv run python scripts/scan_accuracy.py --plans 60 [--out reports/scan_accuracy.json]
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pymupdf  # noqa: E402

from src.takeoff.vector import takeoff  # noqa: E402
from tests.scan_bench import make_plan, score  # noqa: E402


def run(seeds, verbose: bool = False, keep: list | None = None) -> dict:
    """Read each generated plan and summarise; ``keep`` collects each plan's own scores."""
    results, seconds = [], []
    for seed in seeds:
        plan = make_plan(seed)
        t = time.time()
        with pymupdf.open(stream=plan.pdf, filetype="pdf") as doc:
            page = takeoff(doc)["pages"][0]
        seconds.append(time.time() - t)
        s = score(plan, page)
        s["seconds"] = round(seconds[-1], 2)
        results.append(s)
        if verbose:
            st = s["settings"]
            bad = [f"{f['truth']}:{f['err']:+.1%}@{f['confidence']}" for f in s["found"]
                   if f["err"] is not None and abs(f["err"]) > 0.03]
            typical = statistics.median([f["err"] for f in s["found"] if f["err"] is not None] or [0])
            print(seed, f"1:{st['scale']} {st['walls']} {st['dpi']}dpi skew{st['skew']}",
                  "scale" if s["scale_ok"] else "NO-SCALE", f"{len({f['truth'] for f in s['found']})}/{s['named']}",
                  f"typ{typical:+.1%}", bad, "wrong:" if s["wrong"] else "", s["wrong"] or "", flush=True)
    if keep is not None:
        keep.extend(results)
    return summarise(results, seconds)


def summarise(results: list[dict], seconds: list[float]) -> dict:
    named = sum(r["named"] for r in results)
    found = [f for r in results for f in r["found"]]
    unique = sum(len({f["truth"] for f in r["found"]}) for r in results)
    reported = sum(len(r["found"]) + len(r["wrong"]) for r in results)
    errs = sorted(abs(f["err"]) for f in found if f["err"] is not None)
    within = lambda x: round(sum(e <= x for e in errs) / len(errs), 3) if errs else None  # noqa: E731
    sure = [f for f in found if f["err"] is not None and (f["confidence"] or 0) >= 0.8]
    unsure = [f for f in found if f["err"] is not None and (f["confidence"] or 0) < 0.8]
    return {
        "plans": len(results),
        "scale_read": round(sum(r["scale_ok"] for r in results) / len(results), 3),
        "named_rooms": named,
        "rooms_found": round(unique / named, 3) if named else None,
        "reported_correct": round(len(found) / reported, 3) if reported else None,
        "names_exact": round(sum(f["name_ok"] for f in found) / len(found), 3) if found else None,
        "area_error_median": round(statistics.median(errs), 4) if errs else None,
        "area_error_p90": round(errs[int(0.9 * (len(errs) - 1))], 4) if errs else None,
        "area_within_1pct": within(0.01), "area_within_2pct": within(0.02), "area_within_5pct": within(0.05),
        "confident_rooms_within_5pct": round(sum(abs(f["err"]) <= 0.05 for f in sure) / len(sure), 3) if sure else None,
        "share_flagged_low_confidence": round(len(unsure) / (len(sure) + len(unsure)), 3) if found else None,
        "seconds_per_page_median": round(statistics.median(seconds), 2),
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--plans", type=int, default=40)
    ap.add_argument("--start", type=int, default=0)
    ap.add_argument("--out")
    ap.add_argument("--merge", nargs="+", help="per-plan score files (from --detail) to summarise together")
    ap.add_argument("--detail", help="also save each plan's scores here")
    ap.add_argument("--seeds", help="comma-separated plan numbers, instead of --plans/--start")
    ap.add_argument("-v", action="store_true")
    a = ap.parse_args()
    if a.merge:
        rows = [r for f in a.merge for r in json.loads(Path(f).read_text())]
        report = summarise(rows, [r["seconds"] for r in rows])
    else:
        seeds = [int(x) for x in a.seeds.split(",")] if a.seeds else range(a.start, a.start + a.plans)
        rows = []
        report = run(seeds, verbose=a.v, keep=rows)
        if a.detail:
            Path(a.detail).parent.mkdir(parents=True, exist_ok=True)
            Path(a.detail).write_text(json.dumps(rows, default=str) + "\n")
    print(json.dumps(report, indent=2))
    if a.out:
        Path(a.out).parent.mkdir(parents=True, exist_ok=True)
        Path(a.out).write_text(json.dumps(report, indent=2) + "\n")
