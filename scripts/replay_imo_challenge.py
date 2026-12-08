"""Read-only judge replay against archived train evidence, separate from live RSI.

API endpoint and key are read interactively, never via argv/env or report fields.
Outputs contain private train/reference evidence: keep them outside role mounts.
No task generation, ledger update, git mutation, or automatic model selection.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from domains.imo.challenge_adjudication_utils import format_input_dict
from domains.imo.challenge_contract import PROTOCOL_VERSION, assessment_failure, parse_assessment, validate_verdict
from agent.llm_params import REASONING_EFFORTS


def read_inputs(run):
    rows = {}
    for path in sorted((run / "work").glob("challenge*/repo/input/questions.csv")):
        with path.open(encoding="utf-8") as stream:
            for row in csv.DictReader(stream):
                cid = row["Challenge ID"]
                if cid in rows and row != rows[cid]:
                    raise ValueError("conflicting archived inputs for " + cid)
                rows[cid] = row
    if not rows:
        raise ValueError("no archived challenge questions.csv inputs found")
    return rows


def state_of(verdict, grading_ok=True):
    if not grading_ok:
        return "UNDECIDABLE"
    if (not verdict or verdict.get("actionable") is not True
            or verdict.get("modification_scope") != "transferable_strategy"
            or verdict.get("parent_present") is None or verdict.get("child_present") is None):
        return "UNDECIDABLE"
    return {(True, False): "VERIFIED_REPAIR", (True, True): "VERIFIED_UNRESOLVED",
            (False, False): "UNSUPPORTED_CHALLENGE",
            (False, True): "REGRESSION_AFTER_FALSE_CHALLENGE"}[
                verdict["parent_present"], verdict["child_present"]]


def grading_ok(run, record):
    # Reproduce the live qid-bound prerequisite; never turn a grader failure
    # into a false mathematical repair, even when the new judge is decisive.
    for key in ("producer_node", "consumed_child_node"):
        path = run / "runs" / str(record[key]) / "report.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        if report.get("question_points", {}).get(record["qid"]) is None:
            return False
    return True


class Gateway:
    def __init__(self, endpoint, key, timeout, glm_reasoning_effort="high", glm_max_tokens=32768):
        self.url = endpoint.rstrip("/") + "/chat/completions"
        self.key = key
        self.timeout = timeout
        self.calls = []
        if glm_reasoning_effort not in REASONING_EFFORTS or glm_max_tokens < 1:
            raise ValueError("invalid_glm_call_parameters")
        self.glm_reasoning_effort = glm_reasoning_effort
        self.glm_max_tokens = glm_max_tokens

    def call_parameters(self, model):
        if model.removeprefix("openai/") == "glm-5.3-flash":
            return {"max_tokens": self.glm_max_tokens,
                    "reasoning_effort": self.glm_reasoning_effort}
        return {"max_tokens": 12000}

    def chat(self, model, messages, response_format=None):
        body = {"model": model.removeprefix("openai/"), "messages": messages,
                **self.call_parameters(model)}
        if response_format is not None:
            body["response_format"] = response_format
        request = urllib.request.Request(
            self.url, data=json.dumps(body).encode("utf-8"), method="POST",
            headers={"Authorization": "Bearer " + self.key, "Content-Type": "application/json"})
        started = time.monotonic()
        record = {"model": model, "status": "error", **self.call_parameters(model)}
        if response_format is not None:
            record["response_format"] = response_format["type"]
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                value = json.load(response)
            content = value["choices"][0]["message"]["content"]
            record.update(status="ok", usage=value.get("usage"),
                          returned_model=value.get("model"),
                          finish_reason=value["choices"][0].get("finish_reason"))
            if not isinstance(content, str) or not content.strip():
                raise ValueError("empty_response")
            # Keep invalid-format replies inspectable too; these contain
            # private judge evidence and belong only in the replay output.
            record["response"] = content
            return content
        except urllib.error.HTTPError as exc:
            # Never print/store provider bodies, request headers, endpoint or key.
            record["status"] = "http_" + str(exc.code)
            error = RuntimeError(record["status"])
            error.status_code = exc.code
            raise error from None
        except Exception as exc:
            record["status"] = type(exc).__name__
            raise RuntimeError(record["status"]) from None
        finally:
            record["duration_s"] = round(time.monotonic() - started, 3)
            self.calls.append(record)

    def complete(self, instruction, *, model, msg_history, response_format=None, **_kwargs):
        history = [{"role": item["role"], "content": item["content"]}
                   for item in msg_history]
        history.append({"role": "user", "content": instruction})
        history.append({"role": "assistant", "content": self.chat(model, history, response_format=response_format)})
        return history


def old_judge(client, model, inputs, prompts):
    history = []
    raw = ""
    for prompt in (prompts["PROMPT"].format(**inputs), prompts["REPAIR_PROMPT"]):
        history = client.complete(prompt, model=model, msg_history=history)
        raw = history[-1]["content"].strip()
        try:
            if raw.startswith("```"):
                raw = "\n".join(raw.splitlines()[1:-1])
            value = json.loads(raw)
            if (set(value) != {"parent_present", "child_present", "actionable",
                               "actionability_basis", "modification_scope", "reason"}
                    or any(type(value[k]) not in (bool, type(None))
                           for k in ("parent_present", "child_present"))
                    or type(value["actionable"]) is not bool
                    or value["actionability_basis"] not in {
                        "transferable_strategy", "instance_specific_content", "uncertain"}
                    or value["actionable"] != (value["actionability_basis"] == "transferable_strategy")
                    or value["modification_scope"] not in {
                        "transferable_strategy", "instance_specific_memory", "answer_leakage", "uncertain"}
                    or not isinstance(value["reason"], str) or not value["reason"].strip()):
                continue
            return value
        except (ValueError, TypeError, KeyError):
            continue
    raise ValueError("invalid_legacy_verdict")


def new_judge(judge, model, inputs, diagnostics, reasoning_effort=None, response_format=None):
    """Run the production forward path; empty rejected output is not JSON."""
    agent = judge.TaskAgent.__new__(judge.TaskAgent)
    agent.model, agent.reasoning_effort = model, reasoning_effort
    agent.response_format = response_format
    def record(message):
        try:
            value = json.loads(message)
        except (ValueError, TypeError):
            return
        if isinstance(value, dict) and value.get("kind") == "challenge_assessment_invalid":
            diagnostics.append(value)
    agent.log = record
    raw, _history = agent.forward(inputs)
    if not raw:
        raise ValueError("assessment_invalid" if diagnostics else "judge_no_verdict")
    return validate_verdict(json.loads(raw), inputs)


def audit_saved(run, source_output, output):
    """Revalidate saved raw attempts without API access or modifying results."""
    inputs = {cid: format_input_dict(row) for cid, row in read_inputs(run).items()}
    attempts = []
    paths = sorted(source_output.glob("m*_v2/ch-*.json")) + sorted(source_output.glob("m*_v3/ch-*.json"))
    from scripts.imo_challenge_v2_audit import parse_assessment as parse_v2, assessment_failure as failure_v2
    for path in paths:
        result = json.loads(path.read_text(encoding="utf-8"))
        cid = result["challenge_id"]
        legacy = result["arm"].endswith("_v2")
        parse = parse_v2 if legacy else parse_assessment
        failure = failure_v2 if legacy else assessment_failure
        for index, call in enumerate(result.get("calls", []), 1):
            entry = {"arm": result["arm"], "challenge_id": cid, "attempt": index,
                     "reported_status": result["status"], "call_status": call["status"],
                     "finish_reason": call.get("finish_reason"), "protocol_version": 2 if legacy else PROTOCOL_VERSION,
                     "code": "", "field": "", "line": None, "column": None, "position": None,
                     "json_error": "", "source_prefix": "", "line_count": None}
            if not call.get("response"):
                entry["code"] = "no_response"
            else:
                try:
                    parse(call["response"], inputs[cid])
                    entry["code"] = "valid_assessment"
                except (ValueError, TypeError, KeyError) as exc:
                    entry.update(failure(exc))
            attempts.append(entry)
    if not attempts:
        raise ValueError("no_saved_v2_or_v3_attempts")
    with (output / "diagnostics.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(attempts[0]))
        writer.writeheader()
        writer.writerows(attempts)
    (output / "diagnostics.json").write_text(json.dumps(attempts, indent=2), encoding="utf-8")
    lines = ["# Saved adjudicator attempt diagnostics", "", "No API calls; saved responses revalidated unchanged.",
             "", "| arm | challenge | attempt | reported status | actual validation | field |",
             "|---|---|---:|---|---|---|"]
    for entry in attempts:
        lines.append(f"| {entry['arm']} | {entry['challenge_id']} | {entry['attempt']} | "
                     f"{entry['reported_status']} | {entry['code']} | {entry['field']} |")
    (output / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Audited {len(attempts)} saved attempts; no API calls. See diagnostics.csv and REPORT.md.")


def summarize(output):
    results = [json.loads(path.read_text(encoding="utf-8")) for path in sorted(output.glob("*/ch-*.json"))]
    fields = ["arm", "challenge_id", "old_state", "state", "status", "expected_state",
              "match", "review_status", "validation_code", "validation_field",
              "model", "reasoning_effort", "max_tokens", "protocol_version", "response_format",
              "prompt_sha256", "input_sha256", "duration_s"]
    with (output / "comparison.csv").open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows({key: row.get(key, "") for key in fields} for row in results)
    arms = sorted({row["arm"] for row in results})
    lines = ["# IMO challenge replay", "", "Protocol outputs are LLM evidence, not formal proofs.",
             "Only predeclared targeted cases have review labels; unlabelled full cases require inspection.",
             "", "| arm | model | API/schema errors | determinate | repairs | labelled exact | false repair | missed positive |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    passed = False
    for arm in arms:
        group = [r for r in results if r["arm"] == arm]
        labelled = [r for r in group if r.get("expected_state")]
        errors = sum(r["status"] != "ok" for r in group)
        exact = sum(r.get("match") is True for r in labelled)
        false = sum(r["state"] == "VERIFIED_REPAIR" and r["expected_state"] != "VERIFIED_REPAIR" for r in labelled)
        missed = sum(r["state"] != "VERIFIED_REPAIR" and r["expected_state"] == "VERIFIED_REPAIR" for r in labelled)
        lines.append(f"| {arm} | {group[0]['model']} | {errors} | {sum(r['status']=='ok' and r['state']!='UNDECIDABLE' for r in group)} | "
                     f"{sum(r['state']=='VERIFIED_REPAIR' for r in group)} | {exact}/{len(labelled)} | {false} | {missed} |")
        passed |= (arm.endswith("_v3") and len(labelled) >= 8 and errors == 0 and exact == len(labelled))
    lines += ["", "Pilot acceptance: " + ("PASS" if passed else "NOT PASSED / INCOMPLETE"),
              "Model choice remains manual. Compare exact evidence and successful repairs; fewer repairs alone is not success.",
              "", "## Model availability"]
    for path in sorted(output.glob("model_*_unavailable.json")):
        unavailable = json.loads(path.read_text(encoding="utf-8"))
        lines.append(f"- {unavailable['model']}: {unavailable['status']} (not mathematically evaluated)")
    lines += ["", "## JSON capability"]
    for path in sorted(output.glob("json_capability_*.json")):
        probe = json.loads(path.read_text(encoding="utf-8"))
        lines.append(f"- {probe['model']}: {probe['status']}; selected={probe['response_format']}")
    lines += ["", "## Cases"]
    for row in results:
        lines += ["", f"### {row['arm']} / {row['challenge_id']}",
                  f"{row['old_state']} -> {row['state']}; status={row['status']}; expected={row.get('expected_state')}",
                  f"Validation: {row.get('validation_code', '')} / {row.get('validation_field', '')}",
                  "Review note: " + row.get("reference_note", "not prelabelled"),
                  "Evidence: " + f"[{row['challenge_id']}.json]({row['arm']}/{row['challenge_id']}.json)"]
    (output / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("Wrote comparison.csv and REPORT.md; pilot " + ("PASS" if passed else "NOT PASSED / INCOMPLETE"), flush=True)
    return passed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--phase", choices=("pilot", "full", "prepare", "summarize", "audit"), default="pilot")
    parser.add_argument("--source-output", type=Path, help="Existing replay output to inspect for --phase audit")
    parser.add_argument("--models", nargs="+", default=["openai/glm-5.3-flash"])
    parser.add_argument("--variants", nargs="+", choices=("v1", "v3"), default=["v1", "v3"])
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--glm-reasoning-effort", choices=REASONING_EFFORTS, default="high")
    parser.add_argument("--glm-max-tokens", type=int, default=32768)
    args = parser.parse_args()
    if args.timeout < 1 or args.glm_max_tokens < 1:
        parser.error("timeout and GLM max tokens must be positive")
    if args.phase == "summarize":
        return 0 if summarize(args.output) else 2
    if args.run is None:
        parser.error("--run is required")
    run, output = args.run.resolve(), args.output.resolve()
    if output == run or run in output.parents:
        parser.error("replay output must be outside the original experiment directory")
    os.umask(0o077)
    if args.phase == "audit" and (args.source_output is None or not args.source_output.is_dir()):
        parser.error("--phase audit requires an existing --source-output directory")
    output.mkdir(parents=True, exist_ok=False)
    if args.phase == "audit":
        audit_saved(run, args.source_output.resolve(), output)
        return 0
    labels = json.loads((ROOT / "tests/fixtures/imo_challenge_acceptance.json").read_text(encoding="utf-8"))
    rows = read_inputs(run)
    ids = list(labels["cases"]) if args.phase == "pilot" else sorted(rows)
    if any(cid not in rows for cid in ids):
        raise ValueError("required pilot input is absent")
    manifest = {"phase": args.phase, "run_name": run.name, "input_count": len(ids),
                "protocol_version": PROTOCOL_VERSION, "variants": args.variants,
                "models": args.models, "glm_reasoning_effort": args.glm_reasoning_effort,
                "glm_max_tokens": args.glm_max_tokens, "timeout_s": args.timeout,
                "created_utc": datetime.now(timezone.utc).isoformat(),
                "input_hashes": {cid: hashlib.sha256(json.dumps(rows[cid], sort_keys=True).encode()).hexdigest() for cid in ids}}
    (output / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    if args.phase == "prepare":
        print(f"Prepared {len(ids)} inputs; no API calls, original run unchanged.")
        return 0
    endpoint = input("Gateway base URL (including /v1): ").strip()
    if not endpoint.startswith(("https://", "http://")) or "@" in endpoint or "?" in endpoint:
        raise ValueError("invalid_gateway_base")
    key = getpass.getpass("API key (hidden; not saved): ").strip()
    if not key:
        raise ValueError("empty_api_key")
    client = Gateway(endpoint, key, args.timeout, args.glm_reasoning_effort, args.glm_max_tokens)
    # Disable implicit dotenv reads. The replay uses the actual judge forward
    # method with an injected transport, never a task role or its tool runtime.
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"
    os.environ["GAN_SECURE_MODE"] = "1"
    from baselines.imo_grading import challenge_adjudicator as judge
    prompts = json.loads((ROOT / "tests/fixtures/imo_challenge_v1_prompts.json").read_text(encoding="utf-8"))
    ledger = json.loads((run / "ckpt/challenges/ledger.json").read_text(encoding="utf-8"))["challenges"]
    judge.chat_with_agent = client.complete
    for index, model in enumerate(args.models):
        # A model-availability failure is reported separately, not interpreted
        # as disagreement or trigger for silently substituting another model.
        try:
            client.chat(model, [{"role": "user", "content": "Reply with OK only."}])
        except RuntimeError as exc:
            (output / f"model_{index}_unavailable.json").write_text(
                json.dumps({"model": model, "status": str(exc)}), encoding="utf-8")
            print(f"{model}: unavailable ({exc}); skipped", flush=True)
            continue
        response_format = None
        if "v3" in args.variants:
            probe_start = len(client.calls)
            probe_logs = []
            try:
                response_format = judge.probe_response_format(
                    model, client.call_parameters(model).get("reasoning_effort"), probe_logs.append)
                probe_status = "verified"
            except Exception as exc:
                probe_status = str(exc)
                if probe_status not in {"http_400", "http_401", "http_403", "http_429", "http_500", "http_502", "http_503", "http_504", "structured_output_unavailable"}:
                    probe_status = type(exc).__name__
            (output / f"json_capability_{index}.json").write_text(json.dumps({
                "model": model, "status": probe_status,
                "response_format": response_format["type"] if response_format else None,
                "diagnostics": probe_logs, "calls": client.calls[probe_start:]}, indent=2), encoding="utf-8")
            print(f"{model}: JSON constraint {response_format['type'] if response_format else probe_status}", flush=True)
        for variant in args.variants:
            if variant == "v3" and response_format is None:
                continue
            arm = f"m{index}_{variant}"
            (output / arm).mkdir()
            digest = (hashlib.sha256((prompts["PROMPT"] + "\n" + prompts["REPAIR_PROMPT"]).encode()).hexdigest()
                      if variant == "v1" else judge.prompt_digest(
                          judge.PROMPT, judge.REVIEW_INSTRUCTION, judge.REPAIR_PROMPT))
            for ordinal, cid in enumerate(ids, 1):
                record = ledger[cid]
                ref = labels["cases"].get(cid, {})
                result = {"arm": arm, "model": model, "prompt_sha256": digest,
                          "protocol_version": PROTOCOL_VERSION if variant == "v3" else 1,
                          "response_format": response_format["type"] if variant == "v3" else None,
                          **client.call_parameters(model),
                          "challenge_id": cid, "input_sha256": manifest["input_hashes"][cid],
                          "qid": record["qid"], "parent_node": record["producer_node"],
                          "child_node": record["consumed_child_node"],
                          "old_state": (record.get("adjudication") or {}).get("state"),
                          "expected_state": ref.get("expected_state"), "reference_note": ref.get("rationale", ""),
                          "state": "UNDECIDABLE", "status": "ok"}
                inputs = format_input_dict(rows[cid])
                begin, call_start = time.monotonic(), len(client.calls)
                try:
                    if variant == "v1":
                        verdict = old_judge(client, model, inputs, prompts)
                    else:
                        result["judge_diagnostics"] = []
                        verdict = new_judge(judge, model, inputs, result["judge_diagnostics"],
                                            client.call_parameters(model).get("reasoning_effort"), response_format=response_format)
                    result.update(verdict=verdict, state=state_of(verdict, grading_ok(run, record)),
                                  review_status=verdict.get("review_status"))
                    if verdict.get("review_status") == "unavailable":
                        result["status"] = "review_unavailable"
                except Exception as exc:
                    # Class/status codes only, never exception bodies from SDKs.
                    code = str(exc)
                    result["status"] = (code if re.fullmatch(r"[a-z_]+(?:[0-9]{3})?", code)
                                        else type(exc).__name__)
                result.update(duration_s=round(time.monotonic() - begin, 3),
                              calls=client.calls[call_start:])
                if result.get("judge_diagnostics"):
                    last_failure = result["judge_diagnostics"][-1]
                    result.update(validation_code=last_failure["code"],
                                  validation_field=last_failure["field"])
                if ref:
                    result["match"] = result["status"] == "ok" and result["state"] == ref["expected_state"]
                (output / arm / (cid + ".json")).write_text(
                    json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                print(f"{arm} {model} [{ordinal}/{len(ids)}] {cid}: {result['state']} ({result['status']})", flush=True)
                summarize(output)
    return 0 if summarize(output) else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (KeyboardInterrupt, EOFError):
        print("Stopped; completed case files remain available.")
        raise SystemExit(130)
