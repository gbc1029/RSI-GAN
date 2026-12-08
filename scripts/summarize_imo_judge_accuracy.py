"""Compare original 4.1 ledger and saved v3 replays against corrected human labels.

Read-only: model disagreement is not ground truth. No API calls or credentials.
"""
import argparse
import csv
import hashlib
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.replay_imo_challenge import grading_ok, read_inputs, state_of
from domains.imo.challenge_adjudication_utils import format_input_dict
from domains.imo.challenge_contract import validate_verdict

STATES = {"VERIFIED_REPAIR", "VERIFIED_UNRESOLVED", "UNSUPPORTED_CHALLENGE", "REGRESSION_AFTER_FALSE_CHALLENGE"}


def statistics(name, decisions, labels, total):
    reviewed = {cid: decisions[cid] for cid in labels if cid in decisions}
    valid = {cid: r for cid, r in reviewed.items() if r["status"] == "ok" and r["state"] in STATES}
    wrong = sum(r["state"] != labels[cid]["expected_state"] for cid, r in valid.items())
    awards = [cid for cid, r in valid.items() if r["state"] == "VERIFIED_REPAIR"]
    false = sum(labels[cid]["expected_state"] != "VERIFIED_REPAIR" for cid in awards)
    return {"source": name, "archive_total": total, "available_cases": len(decisions),
            "labelled_available": len(reviewed), "labelled_determinate": len(valid),
            "wrong_determinate": wrong, "misjudgment_rate": wrong/len(valid) if valid else None,
            "exact": len(valid)-wrong, "unknown_or_failed": len(reviewed)-len(valid),
            "nonmatch_including_unknown_and_failure": (len(reviewed)-len(valid)+wrong)/len(reviewed) if reviewed else None,
            "repair_awards": len(awards), "false_repairs": false,
            "false_credit_rate": false/len(awards) if awards else None,
            "missed_repairs": sum(cid not in awards for cid in reviewed if labels[cid]["expected_state"] == "VERIFIED_REPAIR"),
            "all_case_api_or_protocol_failures": (None if name == "original_production_4.1"
                else sum(r["status"] != "ok" for r in decisions.values()))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--replay", type=Path, nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run, output = args.run.resolve(), args.output.resolve()
    sources = [p.resolve() for p in args.replay]
    if any(output == p or p in output.parents for p in [run, *sources]):
        parser.error("output must be outside original run and replay directories")
    rows = read_inputs(run)
    raw_labels = (ROOT / "tests/fixtures/imo_challenge_acceptance.json").read_bytes()
    review = json.loads(raw_labels)
    if review["run"] != run.name or not set(review["cases"]) <= set(rows):
        parser.error("labels do not match experiment")
    labels = review["cases"]
    ledger = json.loads((run / "ckpt/challenges/ledger.json").read_text(encoding="utf-8"))["challenges"]
    baseline = {cid: {"state": (ledger[cid].get("adjudication") or {}).get("state", "MISSING"), "status": "ok"} for cid in rows}
    summaries = [statistics("original_production_4.1", baseline, labels, len(rows))]
    comparison = []
    for source in sources:
        files = sorted(source.glob("m*_v3/ch-*.json"))
        if not files:
            parser.error("no saved v3 cases in " + str(source))
        arms = {}
        for path in files:
            item = json.loads(path.read_text(encoding="utf-8"))
            cid, arm = item["challenge_id"], path.parent.name
            if cid not in rows or item["arm"] != arm:
                raise ValueError("unexpected_saved_case")
            if item["input_sha256"] != hashlib.sha256(json.dumps(rows[cid], sort_keys=True).encode()).hexdigest():
                raise ValueError("saved_input_hash_mismatch")
            if any(str(item[k]) != str(ledger[cid][v]) for k, v in (
                    ("qid", "qid"), ("parent_node", "producer_node"), ("child_node", "consumed_child_node"))):
                raise ValueError("saved_case_binding_mismatch")
            if item.get("verdict"):
                validate_verdict(item["verdict"], format_input_dict(rows[cid]))
                if item["verdict"]["model"] != item["model"] or item["state"] != state_of(item["verdict"], grading_ok(run, ledger[cid])):
                    raise ValueError("saved_verdict_mismatch")
            decisions = arms.setdefault(arm, {})
            if cid in decisions:
                raise ValueError("duplicate_saved_case")
            decisions[cid] = item
        for arm, decisions in sorted(arms.items()):
            models = {r["model"] for r in decisions.values()}
            if len(models) != 1:
                raise ValueError("mixed_model_arm")
            name = source.name + "/" + arm + "/" + next(iter(models))
            summaries.append(statistics(name, decisions, labels, len(rows)))
            for cid in sorted(rows):
                new = decisions.get(cid, {"state": "MISSING", "status": "missing"})
                truth = labels.get(cid, {}).get("expected_state", "")
                old = baseline[cid]["state"]
                comparison.append({"source": name, "challenge_id": cid, "qid": ledger[cid]["qid"],
                    "original_4.1_state": old, "new_state": new["state"], "new_status": new["status"],
                    "reviewed_expected_state": truth,
                    "original_matches_review": old == truth if truth else "",
                    "new_matches_review": new["status"] == "ok" and new["state"] == truth if truth else "",
                    "changed_state": old != new["state"] if new["state"] != "MISSING" else "",
                    "needs_review": not truth and new["state"] != "MISSING",
                    "evidence_file": str(source / arm / (cid + ".json")) if cid in decisions else ""})
    os.umask(0o077)
    output.mkdir(parents=True, exist_ok=False)
    payload = {"run": run.name, "labels_sha256": hashlib.sha256(raw_labels).hexdigest(),
               "labelled_total": len(labels), "unlabelled_total": len(rows)-len(labels),
               "note": "Only human-reviewed cases define accuracy; model disagreements are not truth.", "summaries": summaries}
    (output / "ACCURACY.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    for filename, records in (("accuracy.csv", summaries), ("case_comparison.csv", comparison),
                              ("review_queue.csv", [r for r in comparison if r["needs_review"]])):
        with (output / filename).open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(records[0] if records else comparison[0]))
            writer.writeheader()
            writer.writerows(records)
    def pct(value):
        return "N/A" if value is None else f"{value:.2%}"
    lines = ["# Corrected-label adjudicator accuracy", "",
             f"Archive: {len(rows)}; reviewed: {len(labels)}; unreviewed: {len(rows)-len(labels)}.",
             "Original ledger and replay results unchanged. No API calls.", "",
             "| source | reviewed determinate | wrong | error rate | nonmatch incl. unknown/failure | false credit |",
             "|---|---:|---:|---:|---:|---:|"]
    for r in summaries:
        lines.append(f"| {r['source']} | {r['labelled_determinate']}/{r['labelled_available']} | "
                     f"{r['wrong_determinate']} | {pct(r['misjudgment_rate'])} | "
                     f"{pct(r['nonmatch_including_unknown_and_failure'])} | {r['false_repairs']}/{r['repair_awards']} |")
    lines += ["", "Error rate = wrong determinate reviewed decisions / determinate reviewed decisions.",
              "False credit = incorrect repair awards / reviewed repair awards.",
              "Nonmatch also counts unknown/failed decisions; it is not the mathematical error rate.",
              "Original baseline is the production ledger, not the later 4.1/v3 replay.",
              "ch-6-21-1 is correctly relabelled repaired by the actual child mod-11 proof.",
              "Unlabelled cases require proof review; see review_queue.csv. Do not count GLM votes as truth."]
    (output / "REPORT.md").write_text("\n".join(lines)+"\n", encoding="utf-8")
    print(f"Reviewed {len(labels)}/{len(rows)}; original artifacts unchanged.")
    for r in summaries:
        print(f"{r['source']}: wrong {r['wrong_determinate']}/{r['labelled_determinate']} "
              f"({pct(r['misjudgment_rate'])}); false credit {r['false_repairs']}/{r['repair_awards']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
