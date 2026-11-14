#!/usr/bin/env python3
"""Execute the frozen C14 extraction, induction, replay and verification study."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
import csv
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
from statistics import median
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")


def stage_inputs(config, output, root=ROOT):
    """Check the complete frozen manifest before creating an output directory."""
    for item in config["inputs"]:
        path = (root / item["path"]).resolve()
        if not path.is_relative_to(root.resolve()):
            raise ValueError(f"Input escapes source tree: {item['path']}")
        if hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            raise ValueError(f"Input changed: {item['path']}")
    output.mkdir(parents=True, exist_ok=False)
    for item in config["inputs"]:
        target = output / "inputs" / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / item["path"], target)


def selected_report(report, selection, inputs):
    """Select predeclared property scopes without changing their proof evidence."""
    wanted = {(str((inputs / x["path"]).resolve()), x["property_id"]) for x in selection}
    result = deepcopy(report)
    result["models"] = []
    found = set()
    for model in report["models"]:
        entry = deepcopy(model)
        entry["scopes"] = [s for s in entry["scopes"] if (model["path"], s["property_id"]) in wanted]
        if entry["scopes"]:
            result["models"].append(entry)
            found.update((model["path"], s["property_id"]) for s in entry["scopes"])
    result["records"] = [r for r in report["records"] if (r["model"], r["property_id"]) in found]
    result["summaries"] = [r for r in report["summaries"] if (r["model"], r["property_id"]) in found]
    result["errors"] = []  # Extraction failures are retained in evaluation.json and missing_selection.
    result["missing_selection"] = [{"model": m, "property_id": p} for m, p in sorted(wanted - found)]
    return result


def verification_summary(rows, repetitions):
    """Keep censored/error trials; compute timing medians only for consistently solved pairs."""
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row["model"], row["property_id"], row["engine"])].append(row)
    pairs = []
    for (model, prop, engine), trials in sorted(grouped.items()):
        complete = len(trials) == repetitions
        verdicts = {r[k] for r in trials for k in ("baseline", "constrained")}
        comparable = complete and len(verdicts) == 1 and verdicts <= {"sat", "unsat"}
        baseline_solved = complete and len({r['baseline'] for r in trials}) == 1 and all(
            r["baseline"] in {"sat", "unsat"} for r in trials)
        constrained_solved = complete and len({r['constrained'] for r in trials}) == 1 and all(
            r["constrained"] in {"sat", "unsat"} for r in trials)
        base = median(r["baseline_seconds"] for r in trials) if comparable else None
        constrained = median(r["constrained_seconds"] for r in trials) if comparable else None
        pairs.append({"model": model, "property_id": prop, "engine": engine, "trials": len(trials),
                      "baseline_solved_all_trials": baseline_solved,
                      "constrained_solved_all_trials": constrained_solved,
                      "comparable": comparable, "constraints": trials[0]["constraints"],
                      "constraints_unsupported": max(r["constraints_unsupported"] for r in trials),
                      "baseline_median_seconds": base, "constrained_median_seconds": constrained,
                      "speedup": base / constrained if comparable and constrained > 0 else None,
                      "baseline_outcomes": dict(Counter(r["baseline"] for r in trials)),
                      "constrained_outcomes": dict(Counter(r["constrained"] for r in trials)),
                      "inconsistent_trials": sum(not r["consistent"] for r in trials),
                      "cross_trial_verdict_conflict": {"sat", "unsat"} <= verdicts})
    return {"pairs": pairs, "properties_measured": len({(p['model'], p['property_id']) for p in pairs}),
            "engine_pairs": len(pairs),
            "baseline_solved_all_trials": sum(p["baseline_solved_all_trials"] for p in pairs),
            "constrained_solved_all_trials": sum(p["constrained_solved_all_trials"] for p in pairs),
            "comparable_pairs": sum(p["comparable"] for p in pairs),
            "inconsistent_trials": sum(p["inconsistent_trials"] for p in pairs),
            "cross_trial_verdict_conflicts": sum(p["cross_trial_verdict_conflict"] for p in pairs)}


def analyse(evaluation, output):
    """Generate inspectable family metrics, example receipts and a concise research report."""
    metrics, examples = [], []
    for method, run in evaluation["runs"].items():
        for family, counts in sorted(run.get("families", {}).items()):
            proposed = sum(counts.values())
            metrics.append({"method": method, "family": family, "proposed": proposed,
                            **{s: counts.get(s, 0) for s in ("accepted", "rejected", "unknown", "vacuous")},
                            "acceptance_rate": counts.get("accepted", 0) / proposed if proposed else None})
        path = output / "extraction" / f"{method}-constraints/results.json"
        if not path.exists():
            continue
        report = json.loads(path.read_text())
        ordinary = [r for r in report["records"] if not r.get("reuse_from")]
        accepted = [r for r in ordinary if r["status"] == "accepted"]
        write_json(output / f"{method}-quality.json", {
            "accepted": len(accepted), "origins": dict(Counter(r["origin"] for r in accepted)),
            "syntactically_same_as_hypothesis": sum(bool(r.get("syntactically_same_as_hypothesis")) for r in accepted),
            "scope": "Counts are formulas, not independent facts; no logical-independence claim.",
            "masked_candidates": dict(Counter(r["status"] for r in ordinary if r["family"] == "masked_bits")),
            "masked_origin_status": dict(Counter(f"{r['origin']}:{r['status']}" for r in ordinary if r["family"] == "masked_bits")),
        })
        # Prefer small illustrative examples; keep one receipt per method/family.
        for family in sorted({r["family"] for r in accepted}):
            choices = [r for r in accepted if r["family"] == family]
            choices.sort(key=lambda r: ("/examples/" not in r["model"], bool(r.get("syntactically_same_as_hypothesis")), len(r["expression"])))
            record = choices[0]
            model = next(m for m in report["models"] if m["id"] == record["model_id"])
            scopes = [s for s in model["scopes"] if method == "induction" or s["property_id"] == record["property_id"]]
            examples.append({"method": method, "record": record, "hypotheses": scopes,
                             "evidence_root": str(path.parent.relative_to(output))})
    with (output / "family-metrics.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, ["method", "family", "proposed", "accepted", "rejected",
                                        "unknown", "vacuous", "acceptance_rate"])
        writer.writeheader()
        writer.writerows(metrics)
    write_json(output / "representative-evidence.json", examples)
    return metrics, examples


def write_report(output, config, evaluation, verification, metrics, examples):
    settings = config["verification"]
    lines = ["# C14 native extraction and verification study", "",
             "This study uses the frozen, SHA-256-checked input list in [study.json](study.json). "
             "Historical November 11 measurements are a separate dataset.", "",
             "## Protocol", "", config["selection"], "",
             "Extraction and induction use separate model processes with matched finite budgets. "
             "Their proof obligations differ, so their accepted counts are not a method-quality ranking. "
             "Hand-written examples are demonstrations, not independent public benchmarks.", "",
             "```json", json.dumps(config["extraction"], indent=2), "```", "",
             "## Extraction and independent validation", "",
             "| Method | Completed models | Candidates | Accepted | Rejected | Unknown | Vacuous | Resource limits |",
             "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for method, run in evaluation["runs"].items():
        c = run.get("counts", {})
        lines.append(f"| {method} | {run.get('outcomes', {}).get('completed', 0)} | {run.get('candidates', 0)} | "
                     + " | ".join(str(c.get(k, 0)) for k in ("accepted", "rejected", "unknown", "vacuous"))
                     + f" | {len(run.get('resource_limits', []))} |")
    lines += ["", "Candidate counts include saved partial-model reports as well as completed models; "
              "resource-limited models contribute no candidate records."]
    for method, run in evaluation["runs"].items():
        lines += ["", f"**{method} replay:** `{json.dumps(run.get('replay', {}))}`", ""]
    lines += ["See [per-model/property results](extraction/comparison.csv), "
              "[family acceptance rates](family-metrics.csv), and "
              "[full evaluation configuration and outcomes](extraction/evaluation.json). "
              "Resource-limited models have no accepted evidence; partial and failed cases remain in the denominator.", "",
              "Family counts can include the property itself and redundant consequences. "
              "The method-quality JSON files distinguish exact-hypothesis matches and proposal origins. "
              "A zero accepted masked-bit count is a negative finding for that configuration, not evidence that masks are unsupported. "
              "Full-word fixed masks are classified as equality/array facts; masks simplifying to an earlier bound are deduplicated.", "",
              "## Representative evidence", ""]
    for example in examples:
        r, root = example["record"], example["evidence_root"]
        lines += [f"### {example['method']}: {r['family']} ({r['id']})", "",
                  f"Input: `{Path(r['model']).relative_to(output / 'inputs')}`; scope: `{r['scope']}`.", "",
                  "```smt2", r["expression"], "```", ""]
        for obligation in r.get("obligations", [r]):
            lines.append(f"- [{obligation.get('kind', 'implication')} obligation]({root}/{obligation['obligation']})")
        for scope in example["hypotheses"]:
            lines.append(f"- [{scope['name']} hypothesis]({root}/{scope['obligation']})")
        lines.append("")
    lines += ["## Pono verification", "", config["verification"]["selection"], "",
              f"Each selected property is run {settings['repetitions']} times per variant, sequentially, "
              f"with {'alternating' if settings['alternate_order'] else 'baseline-first'} order. "
              "The constrained variant adds `bad OR C`, an already-valid formula; it removes no states. "
              f"This tests redundant encodings, not transition pruning. Each Pono call has a {settings['timeout_seconds']}-second wall timeout "
              f"and bound {settings['bound']}. Engines: {', '.join(settings['engines'])}. UNSAT/SAT are solved; timeout/unknown remain censored. "
              "Timing medians and ratios are reported only when every trial solves both variants with the same verdict. "
              "Unsupported emitted constraints and zero-constraint cases remain explicit.", "",
              f"Selected properties: {len(config['verification']['properties'])}; measured: {verification['properties_measured']}; "
              f"missing extraction evidence: {len(verification['missing_selection'])}.", "",
              f"Solved property/engine pairs in all trials: baseline {verification['baseline_solved_all_trials']}, "
              f"constrained {verification['constrained_solved_all_trials']}. "
              f"Comparable pairs: {verification['comparable_pairs']}. "
              f"Within-trial inconsistencies: {verification['inconsistent_trials']}; "
              f"cross-trial verdict conflicts: {verification['cross_trial_verdict_conflicts']}.", "",
              "See [per-property medians, outcomes and selection failures](verification-summary.json) "
              "and [all timed pairs](verification-trials.json). No overall speedup is inferred from this small repeated study. "
              "Reported Pono times include parsing but exclude extraction/validation/replay; "
              "the extraction report supplies those preprocessing costs separately.", "",
              "## Reproduction and limitations", "",
              "[Provenance](provenance.json) records the source commit, run ID and dependency versions. "
              "Run `nix-shell --run 'bash scripts/run_c14.sh'` from that commit, or invoke "
              "`python scripts/run_c14_study.py --out NEW_DIRECTORY` in the pinned environment. "
              "The latter accepts `--config` for an explicitly separate protocol.", "",
              "Pono and both SMT solvers remain trusted. Replay is not proof-kernel certification. "
              "The budgets truncate the implemented finite search; no exhaustive logical consequence claim is made. "
              "The HWMCC collection is a previously selected subset, and CAV18 model variants are correlated. "
              "Inductive invariants are evaluated and replayed but are not inserted into Pono by this study.", ""]
    (output / "c14-results.md").write_text("\n".join(lines))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "research/c14-study.json")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())
    output = args.out.resolve()
    stage_inputs(config, output)
    write_json(output / "study.json", config)
    from importlib.metadata import version
    write_json(output / "provenance.json", {
        "commit": os.environ.get("ORX_COMMIT", "unrecorded"), "run_id": os.environ.get("ORX_RUN_ID"),
        "python": sys.version, "platform": platform.platform(),
        "dependencies": {name: version(name) for name in ("z3-solver", "cvc5", "pytest")},
        "protocol_sha256": hashlib.sha256(args.config.read_bytes()).hexdigest(),
    })
    print("C14 protocol:", json.dumps(config["extraction"]), flush=True)
    command = [sys.executable, str(ROOT / "scripts/evaluate.py"), "--benchmarks", str(output / "inputs"),
               "--out", str(output / "extraction")]
    for key, value in config["extraction"].items():
        command.append("--" + key.replace("_", "-"))
        if isinstance(value, list):
            command.extend(str(v) for v in value)
        else:
            command.append(str(value))
    extraction_code = subprocess.run(command, cwd=ROOT).returncode
    evaluation = json.loads((output / "extraction/evaluation.json").read_text())
    metrics, examples = analyse(evaluation, output)
    report_path = output / "extraction/implied-constraints/results.json"
    report = json.loads(report_path.read_text()) if report_path.exists() else {"models": [], "records": [], "summaries": []}
    selection = selected_report(report, config["verification"]["properties"], output / "inputs")
    # Keep the selection beside its original report: SMT paths remain valid.
    report_path.parent.mkdir(parents=True, exist_ok=True)
    selected_path = report_path.parent / "verification-selection.json"
    write_json(selected_path, selection)
    from btor2sieve import verify
    settings = config["verification"]
    rows, errors = [], []
    verification_code = 0
    for trial in range(settings["repetitions"]):
        print(f"Verification repetition {trial + 1}/{settings['repetitions']}", flush=True)
        result, code = verify.run(selected_path, output / f"verification-{trial + 1}",
                                  engines=settings["engines"], bound=settings["bound"],
                                  timeout=settings["timeout_seconds"], keep_files=True,
                                  baseline_first=not (settings["alternate_order"] and trial % 2),
                                  log=lambda message: print(message, flush=True))
        rows.extend(dict(r, repetition=trial + 1) for r in result["runs"])
        errors.extend(dict(e, repetition=trial + 1) for e in result["errors"])
        verification_code |= code
        write_json(output / "verification-trials.json", rows)
    summary = verification_summary(rows, settings["repetitions"])
    summary.update(missing_selection=selection["missing_selection"], errors=errors)
    write_json(output / "verification-summary.json", summary)
    write_report(output, config, evaluation, summary, metrics, examples)
    code = int(bool(extraction_code or verification_code or summary["missing_selection"]
                    or summary["cross_trial_verdict_conflicts"]))
    write_json(output / "study-status.json", {"status": "incomplete" if code else "completed",
               "extraction_exit_code": extraction_code, "verification_exit_code": verification_code})
    print("C14 final verification summary:", json.dumps({k: v for k, v in summary.items() if k != "pairs"}), flush=True)
    print(f"C14 report: {output / 'c14-results.md'}", flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
