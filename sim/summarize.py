#!/usr/bin/env python
"""Prints a Markdown summary of one or more sim result.json files."""

from __future__ import annotations

import json
import sys


def main(paths: list[str]) -> None:
    results = [json.load(open(p)) for p in paths]
    print("| scenario | seed | users | days | wall s | parse requests | parse ok | signup attempts | trial keys "
          "| violations | unexpected exceptions |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for r in results:
        c = r["counters"]
        print(f"| {r['scenario']} | {r['seed']} | {r['users']:,} | {r['simulated_days']} | {r['wall_seconds']:.0f} "
              f"| {c.get('parse_requests', 0):,} | {c.get('parse_ok', 0):,} | {c.get('signup_attempts', 0):,} "
              f"| {c.get('trial_keys', 0):,} | {sum(r['violations'].values())} "
              f"| {sum(r['unexpected_exceptions'].values())} |")
    for r in results:
        print(f"\n### {r['scenario']} (seed {r['seed']})\n")
        print("Violations:", json.dumps(r["violations"]) if r["violations"] else "none")
        print("\nUnexpected exceptions:", json.dumps(r["unexpected_exceptions"]) if r["unexpected_exceptions"] else "none")
        f = {k: v for k, v in r["final"].items() if k != "http_slice"}
        print("\nFinal checks:", json.dumps(f))
        print("\nHTTP slice:", json.dumps(r["final"].get("http_slice")))
        print("\nClasses:", json.dumps(r["class_counts"]))
        print("\nCounters:", json.dumps(r["counters"]))
        mem = r["memory"]
        if mem:
            print("\n| snapshot | keys | usage_events len | categories without TTL | RSS MB |")
            print("|---|---|---|---|---|")
            for m in mem:
                print(f"| {m['at']} | {m['keys_total']:,} | {m['list_lengths']['usage_events']:,} "
                      f"| {', '.join(m['categories_without_ttl'])} | {m['rss_mb']} |")
        monthly = r["monthly_checks"]
        bad = [m for m in monthly if m["usage_bad"] or m["balances_bad"] or m["low_cap_over_cap"]]
        print(f"\nMonth-end checks: {len(monthly)} months, {len(bad)} with a mismatch or a cap overshoot; "
              f"max LLM cap overshoot ${max((m['max_overshoot_usd'] for m in monthly), default=0)}")
        for kind, ex in r["violation_examples"].items():
            print(f"\n- {kind}: {json.dumps(ex[:2])[:600]}")


if __name__ == "__main__":
    main(sys.argv[1:])
