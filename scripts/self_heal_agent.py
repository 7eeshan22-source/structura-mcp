#!/usr/bin/env python3
"""Autonomous triage for StructuraMCP extraction failures.

Subcommands
-----------
regress   Run the deterministic pipeline on the synthetic messy sample PDFs
          (tests/fixtures/samples.py), score field-level accuracy against ground
          truth and compare with tests/fixtures/baseline_accuracy.json.
triage    Read failed-extraction logs (JSONL written by the pipeline, plus the
          regression's own failures), infer what unknown table headers mean by
          profiling their column values, and draft a parser patch that extends
          HEADER_SYNONYMS in src/extractors/deterministic.py. Writes a unified diff
          and a Markdown report; ``--apply`` edits the file in place.
nightly   regress -> triage --apply when accuracy dropped or failures exist ->
          regress again. Keeps the patch only if accuracy did not get worse, updates
          the baseline when it improved, writes a PR body, and sets GitHub Actions
          outputs (``changed``, ``accuracy_dropped``). ``--open-pr`` pushes a branch
          and opens the PR through the GitHub REST API when not using the workflow's
          create-pull-request step.

Patches are drafts: they are only ever proposed through a pull request for review.
Optional ``--llm`` asks the configured LLM provider to review ambiguous columns.
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.extractors import deterministic as det  # noqa: E402
from src.extractors.pipeline import score_document, validate_lenient  # noqa: E402
from src.schemas import resolve_schema  # noqa: E402

DET_PATH = ROOT / "src" / "extractors" / "deterministic.py"
BASELINE_PATH = ROOT / "tests" / "fixtures" / "baseline_accuracy.json"
REPORT_DIR = ROOT / "reports"
PATCH_DIR = ROOT / "patches"
BEGIN = "# --- BEGIN HEADER_SYNONYMS (managed by scripts/self_heal_agent.py) ---"
END = "# --- END HEADER_SYNONYMS ---"
DROP_TOLERANCE = 0.01
NUMERIC_ORDER = {
    "boq": ["qty", "rate", "amount"],
    "invoice": ["qty", "unit_price", "vat_rate", "net_amount"],
    "quote": ["qty", "unit_price", "amount", "lead_time_days"],
    "spec_sheet": [],
}
AMOUNT_FIELD = {"boq": "amount", "invoice": "net_amount", "quote": "amount"}
PRICE_FIELD = {"boq": "rate", "invoice": "unit_price", "quote": "unit_price"}
TEXT_FIELD = {"boq": "description", "invoice": "description", "quote": "description", "spec_sheet": "name"}


# ---------------------------------------------------------------------------
# Regression
# ---------------------------------------------------------------------------
def _close(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    a, b = Decimal(str(a)), Decimal(str(b))
    return abs(a - b) <= max(abs(b) * Decimal("0.005"), Decimal("0.011"))


def _norm_text(s: Any) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def _text_ok(pred: Any, exp: Any) -> bool:
    p, e = _norm_text(pred), _norm_text(exp)
    if not p or not e:
        return p == e
    return e.startswith(p) and len(p) >= min(len(e), 30) or difflib.SequenceMatcher(None, p, e).ratio() >= 0.85


def score_sample(schema: str, document: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    spec = resolve_schema(schema)
    assert spec is not None
    items_field = spec.line_items_field
    exp_items = expected.get(items_field, [])
    pred_items = list(document.get(items_field, []))
    correct = total = 0
    missing = 0
    used: set[int] = set()
    for exp in exp_items:
        match_idx = None
        for idx, pred in enumerate(pred_items):
            if idx in used:
                continue
            if exp.get("item_code") and pred.get("item_code") == exp["item_code"]:
                match_idx = idx
                break
            text_key = "name" if schema == "spec_sheet" else "description"
            if not exp.get("item_code") and _text_ok(pred.get(text_key), exp.get(text_key)):
                match_idx = idx
                break
        fields = [k for k in exp if k != "item_code"]
        total += len(fields)
        if match_idx is None:
            missing += 1
            continue
        used.add(match_idx)
        pred = pred_items[match_idx]
        for k in fields:
            if isinstance(exp[k], (Decimal, int, float)) and not isinstance(exp[k], bool):
                correct += _close(pred.get(k), exp[k])
            else:
                correct += _text_ok(pred.get(k), exp[k]) if exp[k] is not None else pred.get(k) in (None, "")
    extra = len(pred_items) - len(used)
    header_keys = [k for k in expected if k != items_field]
    for k in header_keys:
        total += 1
        v = expected[k]
        correct += _close(document.get(k), v) if isinstance(v, Decimal) else _text_ok(document.get(k), v)
    denom = total + extra * 3
    return {"accuracy": round(correct / denom, 4) if denom else 1.0, "missing_items": missing, "extra_items": extra,
            "expected_items": len(exp_items), "predicted_items": len(pred_items)}


def run_regression() -> dict[str, Any]:
    from tests.fixtures.samples import SAMPLES

    results: dict[str, Any] = {}
    failures: list[dict[str, Any]] = []
    for name, builder in SAMPLES.items():
        data, schema, expected = builder()
        spec = resolve_schema(schema)
        assert spec is not None
        raw = det.extract(data, schema)
        model, _ = validate_lenient(spec, raw.document)
        confidence, breakdown, _ = score_document(spec, model, raw.stats)
        document = model.model_dump(mode="python")
        result = score_sample(schema, document, expected)
        result.update(schema=schema, confidence=confidence)
        results[name] = result
        if result["accuracy"] < 0.95 or confidence < 0.8:
            failures.append({"sample": name, "schema": schema, "confidence": confidence, "breakdown": breakdown,
                             "stats": raw.stats.as_dict()})
    mean = round(sum(r["accuracy"] for r in results.values()) / len(results), 4)
    return {"generated_at": datetime.now(UTC).isoformat(), "mean_accuracy": mean, "samples": results,
            "failures": failures}


def compare_to_baseline(report: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    drops = []
    for name, res in report["samples"].items():
        base = baseline.get("samples", {}).get(name, {}).get("accuracy")
        if base is not None and res["accuracy"] < base - DROP_TOLERANCE:
            drops.append(f"{name}: {base:.3f} -> {res['accuracy']:.3f}")
    base_mean = baseline.get("mean_accuracy")
    if base_mean is not None and report["mean_accuracy"] < base_mean - DROP_TOLERANCE:
        drops.append(f"mean: {base_mean:.3f} -> {report['mean_accuracy']:.3f}")
    return drops


def load_baseline() -> dict[str, Any]:
    return json.loads(BASELINE_PATH.read_text()) if BASELINE_PATH.exists() else {}


def save_baseline(report: dict[str, Any]) -> None:
    slim = {"mean_accuracy": report["mean_accuracy"],
            "samples": {k: {"accuracy": v["accuracy"]} for k, v in report["samples"].items()}}
    BASELINE_PATH.write_text(json.dumps(slim, indent=2, sort_keys=True) + "\n")


# ---------------------------------------------------------------------------
# Triage: infer meaning of unmapped header columns
# ---------------------------------------------------------------------------
def read_failure_log(path: Path, limit: int = 2000) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines()[-limit:]:
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def _column(rows: list[list[Any]], idx: int) -> list[str | None]:
    return [(r[idx] if idx < len(r) else None) for r in rows]


def _is_unit(v: str) -> bool:
    return det.normalize_unit(v) in det.KNOWN_UNITS or v.strip().lower() in det.UNIT_ALIASES


def infer_columns(schema: str, headers: list[str], rows: list[list[Any]]) -> dict[str, tuple[str, str]]:
    """Return {header_text: (field, reason)} for headers the matcher does not know."""
    matcher = det.HeaderMatcher(schema)
    known: dict[int, str] = {}
    unknown: list[int] = []
    for idx, h in enumerate(headers):
        if not h or not h.strip():
            continue
        fld = matcher.match(h)
        if fld:
            known[idx] = fld
        else:
            unknown.append(idx)
    inferred: dict[int, tuple[str, str]] = {}
    numeric_cols: list[int] = []
    for idx in unknown:
        values = [v for v in _column(rows, idx) if v not in (None, "")]
        if not values:
            continue
        numeric_share = sum(det.looks_numeric(v) for v in values) / len(values)
        if numeric_share >= 0.7:
            numeric_cols.append(idx)
            continue
        if sum(_is_unit(v) for v in values) / len(values) >= 0.7:
            inferred[idx] = ("unit", f"{sum(_is_unit(v) for v in values)}/{len(values)} values are units of measure")
        elif sum(len(v) for v in values) / len(values) >= 15:
            inferred[idx] = (TEXT_FIELD[schema], "long free-text values")
        elif schema != "spec_sheet" and all(re.fullmatch(r"[A-Z]{0,4}[\-/]?\d{1,4}(?:[.\-/]\d{1,4}){0,3}[a-z]?", v.strip()) for v in values):
            inferred[idx] = ("item_code", "short code-like identifiers")
        elif schema == "spec_sheet":
            inferred[idx] = ("value", "short values next to attribute names")
    taken = set(known.values()) | {f for f, _ in inferred.values()}
    if schema in AMOUNT_FIELD and numeric_cols:
        cols = {f: i for i, f in known.items()} | {f: i for i, (f, _) in inferred.items()}
        qty_i, price_i = cols.get("qty"), cols.get(PRICE_FIELD[schema])
        if qty_i is not None and price_i is not None and AMOUNT_FIELD[schema] not in taken:
            for idx in numeric_cols:
                matches = checked = 0
                for r in rows:
                    q, p, a = (det.parse_number(_column([r], i)[0]) for i in (qty_i, price_i, idx))
                    if q is not None and p is not None and a is not None:
                        checked += 1
                        matches += abs(q * p - a) <= max(abs(a) * Decimal("0.01"), Decimal("0.02"))
                if checked and matches / checked >= 0.8:
                    inferred[idx] = (AMOUNT_FIELD[schema], f"equals qty x {PRICE_FIELD[schema]} in {matches}/{checked} rows")
                    taken.add(AMOUNT_FIELD[schema])
                    break
    remaining = [f for f in NUMERIC_ORDER.get(schema, []) if f not in taken]
    for idx in sorted(i for i in numeric_cols if i not in inferred):
        if remaining:
            inferred[idx] = (remaining.pop(0), "positional: next unmapped numeric field")
    return {headers[i].strip(): v for i, v in inferred.items()}


def collect_proposals(entries: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    """schema -> normalized synonym -> {field, reasons, count}."""
    proposals: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    for entry in entries:
        schema = entry.get("schema")
        headers = entry.get("all_headers") or []
        rows = entry.get("sample_rows") or []
        if schema not in det.HEADER_SYNONYMS or not headers or not rows:
            continue
        for header, (fld, reason) in infer_columns(schema, headers, rows).items():
            norm = det.normalize_header(header)
            if not norm or len(norm) > 40:
                continue
            slot = proposals[schema].setdefault(norm, {"field": fld, "reasons": set(), "count": 0, "raw": header})
            if slot["field"] != fld:
                slot["conflict"] = True
            slot["reasons"].add(reason)
            slot["count"] += 1
    return proposals


def unmapped_entries(failure_records: list[dict[str, Any]], regression: dict[str, Any] | None) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for rec in failure_records:
        entries.extend((rec.get("stats") or {}).get("unmapped_headers") or [])
    if regression:
        for fail in regression.get("failures", []):
            entries.extend(fail["stats"].get("unmapped_headers") or [])
    return entries


def render_block(synonyms: dict[str, dict[str, tuple[str, ...]]]) -> str:
    lines = [BEGIN, "HEADER_SYNONYMS: dict[str, dict[str, tuple[str, ...]]] = {"]
    for schema, fields in synonyms.items():
        lines.append(f"    {schema!r}: {{")
        for fld, words in fields.items():
            inner = ", ".join(json.dumps(w) for w in words)
            lines.append(f"        {fld!r}: ({inner}{',' if len(words) == 1 else ''}),")
        lines.append("    },")
    lines.append("}")
    lines.append(END)
    return "\n".join(lines).replace("'", '"')


def draft_patch(proposals: dict[str, dict[str, dict[str, Any]]]) -> tuple[str, str, list[dict[str, Any]]]:
    current = {s: dict(f) for s, f in det.HEADER_SYNONYMS.items()}
    accepted: list[dict[str, Any]] = []
    for schema, props in proposals.items():
        for synonym, info in sorted(props.items()):
            if info.get("conflict"):
                continue
            fld = info["field"]
            existing = {det.normalize_header(w) for words in current[schema].values() for w in words}
            if synonym in existing:
                continue
            current[schema][fld] = tuple(current[schema].get(fld, ())) + (synonym,)
            accepted.append({"schema": schema, "field": fld, "synonym": synonym, "raw_header": info["raw"],
                             "evidence": sorted(info["reasons"]), "occurrences": info["count"]})
    source = DET_PATH.read_text(encoding="utf-8")
    start, end = source.index(BEGIN), source.index(END) + len(END)
    new_source = source[:start] + render_block(current) + source[end:]
    diff = "".join(difflib.unified_diff(
        source.splitlines(keepends=True), new_source.splitlines(keepends=True),
        fromfile="a/src/extractors/deterministic.py", tofile="b/src/extractors/deterministic.py",
    ))
    return new_source, diff, accepted


def llm_review(accepted: list[dict[str, Any]], entries: list[dict[str, Any]]) -> str:
    """Ask the configured LLM to sanity-check proposals (advisory text only)."""
    import asyncio

    from src.config import get_settings
    from src.extractors.llm_fallback import build_llm

    settings = get_settings()
    llm = build_llm(settings)
    if llm is None:
        return "LLM review skipped: no provider configured."
    schema = {"type": "object", "additionalProperties": False, "required": ["verdicts", "notes"],
              "properties": {"verdicts": {"type": "array", "items": {
                  "type": "object", "additionalProperties": False, "required": ["synonym", "field", "agree", "reason"],
                  "properties": {"synonym": {"type": "string"}, "field": {"type": "string"},
                                 "agree": {"type": "boolean"}, "reason": {"type": "string"}}}},
                  "notes": {"type": "string"}}}
    prompt = ("Review these proposed table-header synonyms for a PDF line-item parser. For each, say whether "
              "the header plausibly means that field given the sample rows.\n\nProposals:\n"
              + json.dumps(accepted, indent=1) + "\n\nEvidence:\n" + json.dumps(entries[:5], default=str)[:6000])
    raw, _, _ = asyncio.run(llm.complete_json("You review parser patches. Be strict.", prompt, [], schema, "review"))
    data = json.loads(raw)
    lines = [f"- `{v['synonym']}` -> `{v['field']}`: {'agree' if v['agree'] else 'DISAGREE'} - {v['reason']}"
             for v in data["verdicts"]]
    return "\n".join(lines + ["", data.get("notes", "")])


def write_report(path: Path, regression: dict[str, Any] | None, drops: list[str], accepted: list[dict[str, Any]],
                 after: dict[str, Any] | None, review: str | None) -> None:
    out = ["# StructuraMCP self-heal report", "", f"Generated {datetime.now(UTC).isoformat()}", ""]
    if regression:
        out += ["## Regression (before)", "", "| sample | schema | accuracy | confidence | items (pred/exp) |",
                "|---|---|---|---|---|"]
        for name, r in regression["samples"].items():
            after_acc = f" -> {after['samples'][name]['accuracy']:.3f}" if after else ""
            out.append(f"| {name} | {r['schema']} | {r['accuracy']:.3f}{after_acc} | {r['confidence']:.2f} | "
                       f"{r['predicted_items']}/{r['expected_items']} |")
        out += ["", f"Mean accuracy: {regression['mean_accuracy']:.3f}"
                + (f" -> {after['mean_accuracy']:.3f}" if after else ""), ""]
    if drops:
        out += ["## Accuracy drops vs baseline", ""] + [f"- {d}" for d in drops] + [""]
    out += ["## Drafted parser patch", ""]
    if accepted:
        out += ["| schema | header | -> field | evidence |", "|---|---|---|---|"]
        out += [f"| {a['schema']} | `{a['raw_header']}` | `{a['field']}` | {'; '.join(a['evidence'])} |" for a in accepted]
    else:
        out.append("No synonym changes could be inferred automatically; see failures above for manual review.")
    if review:
        out += ["", "## LLM review", "", review]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n", encoding="utf-8")


def set_output(name: str, value: str) -> None:
    gh = os.environ.get("GITHUB_OUTPUT")
    if gh:
        with open(gh, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")
    print(f"{name}={value}")


def open_pull_request(branch: str, title: str, body: str) -> str:
    """Commit, push and open a PR via the GitHub REST API (GITHUB_TOKEN + GITHUB_REPOSITORY)."""
    import httpx

    repo, token = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
    base = os.environ.get("BASE_BRANCH", "main")
    subprocess.run(["git", "checkout", "-B", branch], check=True, cwd=ROOT)
    subprocess.run(["git", "add", "src/extractors/deterministic.py", "tests/fixtures/baseline_accuracy.json", "reports"],
                   check=True, cwd=ROOT)
    subprocess.run(["git", "commit", "-m", title], check=True, cwd=ROOT)
    subprocess.run(["git", "push", "-f", "origin", branch], check=True, cwd=ROOT)
    resp = httpx.post(f"https://api.github.com/repos/{repo}/pulls",
                      headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"},
                      json={"title": title, "head": branch, "base": base, "body": body}, timeout=30)
    resp.raise_for_status()
    return resp.json()["html_url"]


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def cmd_regress(args: argparse.Namespace) -> int:
    report = run_regression()
    REPORT_DIR.mkdir(exist_ok=True)
    (REPORT_DIR / "regression.json").write_text(json.dumps(report, indent=2, default=str))
    drops = compare_to_baseline(report, load_baseline())
    for name, r in report["samples"].items():
        print(f"{name:28s} {r['schema']:10s} acc={r['accuracy']:.3f} conf={r['confidence']:.2f}")
    print(f"mean accuracy {report['mean_accuracy']:.3f}")
    set_output("accuracy_dropped", "true" if drops else "false")
    if args.update_baseline:
        save_baseline(report)
    if drops:
        print("ACCURACY DROPPED:\n  " + "\n  ".join(drops))
        return 1 if args.fail_on_drop else 0
    return 0


def cmd_triage(args: argparse.Namespace) -> int:
    records = read_failure_log(Path(args.log))
    regression = run_regression() if args.with_regression else None
    entries = unmapped_entries(records, regression)
    proposals = collect_proposals(entries)
    new_source, diff, accepted = draft_patch(proposals)
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    if diff:
        PATCH_DIR.mkdir(exist_ok=True)
        (PATCH_DIR / f"self-heal-{stamp}.diff").write_text(diff)
        if args.apply:
            DET_PATH.write_text(new_source, encoding="utf-8")
    review = llm_review(accepted, entries) if args.llm and accepted else None
    write_report(REPORT_DIR / "self_heal_report.md", regression, [], accepted, None, review)
    print(diff or "no patch drafted")
    return 0


def cmd_nightly(args: argparse.Namespace) -> int:
    baseline = load_baseline()
    before = run_regression()
    drops = compare_to_baseline(before, baseline)
    set_output("accuracy_dropped", "true" if drops else "false")
    entries = unmapped_entries(read_failure_log(Path(args.log)), before)
    accepted: list[dict[str, Any]] = []
    after = None
    changed = False
    if entries:
        original = DET_PATH.read_text(encoding="utf-8")
        new_source, diff, accepted = draft_patch(collect_proposals(entries))
        if diff:
            DET_PATH.write_text(new_source, encoding="utf-8")
            after = _fresh_regression()
            if after["mean_accuracy"] + 1e-9 < before["mean_accuracy"]:
                DET_PATH.write_text(original, encoding="utf-8")  # patch made things worse: discard
                accepted, after = [], None
            else:
                changed = True
                if after["mean_accuracy"] > baseline.get("mean_accuracy", 0):
                    save_baseline(after)
    review = llm_review(accepted, entries) if args.llm and accepted else None
    write_report(REPORT_DIR / "self_heal_report.md", before, drops, accepted, after, review)
    changed = changed or bool(drops)
    set_output("changed", "true" if changed else "false")
    title = ("fix(parser): self-heal header synonyms" if accepted else "chore: extraction accuracy dropped")
    (REPORT_DIR / "pr_title.txt").write_text(title + "\n")
    if changed and args.open_pr:
        url = open_pull_request(f"self-heal/{datetime.now(UTC):%Y%m%d}", title,
                                (REPORT_DIR / "self_heal_report.md").read_text())
        print(f"opened {url}")
    return 0


def _fresh_regression() -> dict[str, Any]:
    """Re-run the regression in a subprocess so the patched module is re-imported."""
    out = subprocess.run([sys.executable, str(Path(__file__)), "regress", "--json"], capture_output=True, text=True,
                         cwd=ROOT, check=True)
    return json.loads(out.stdout.split("\n@@JSON@@\n", 1)[1])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("regress", help="run sample regression")
    p.add_argument("--update-baseline", action="store_true")
    p.add_argument("--fail-on-drop", action="store_true")
    p.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    p = sub.add_parser("triage", help="draft a parser patch from failure logs")
    p.add_argument("--log", default=os.environ.get("STRUCTURA_FAILURE_LOG", "logs/failed_extractions.jsonl"))
    p.add_argument("--with-regression", action="store_true")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--llm", action="store_true")
    p = sub.add_parser("nightly", help="regress, self-heal, and prepare a PR")
    p.add_argument("--log", default=os.environ.get("STRUCTURA_FAILURE_LOG", "logs/failed_extractions.jsonl"))
    p.add_argument("--llm", action="store_true")
    p.add_argument("--open-pr", action="store_true")
    args = parser.parse_args(argv)
    if args.cmd == "regress" and args.json:
        report = run_regression()
        print("\n@@JSON@@\n" + json.dumps(report, default=str))
        return 0
    return {"regress": cmd_regress, "triage": cmd_triage, "nightly": cmd_nightly}[args.cmd](args)


if __name__ == "__main__":
    raise SystemExit(main())
