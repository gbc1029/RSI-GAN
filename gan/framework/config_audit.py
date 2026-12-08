"""Configuration adoption and runtime observations; never an effectiveness gate."""
from __future__ import annotations

import copy
import json

from gan.framework.execution_contract import fingerprint


def snapshot(config):
    """Capture before healing/clamping mutates the planner's draft."""
    return copy.deepcopy(config)


def _read(path):
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def _name(value):
    return str(value).replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".py")


def audit(meta, trajectory_path, parent_config=None):
    requested = meta.get("config_requested")
    persisted = _read(meta.get("design_path"))
    parent = parent_config if isinstance(parent_config, dict) else None
    rows, runtime, calls, inputs, stops = [], [], {}, [], []
    malformed = 0
    try:
        with open(trajectory_path, encoding="utf-8") as stream:
            for line_no, line in enumerate(stream, 1):
                try:
                    row = json.loads(line)
                    if not isinstance(row, dict):
                        raise ValueError("not an object")
                except ValueError:
                    malformed += 1
                    continue
                if row.get("kind") == "input" and isinstance(row.get("text"), str):
                    inputs.append((line_no, row["text"]))
                elif row.get("kind") == "runtime_config" and row.get("version") == 1:
                    runtime.append((line_no, row))
                elif row.get("kind") == "tool_call":
                    name = _name(row.get("tool", ""))
                    calls[name] = calls.get(name, 0) + 1
                elif row.get("kind") in ("token_budget_stop", "tool_budget_stop"):
                    stops.append((line_no, row))
        coverage = "partial" if malformed else "scanned"
    except OSError:
        coverage = "missing"

    def add(key, requested_value, effective, *, adoption, use="unknown", evidence=None):
        changed = None
        if isinstance(requested, dict) and parent is not None:
            if key.startswith("cost."):
                sub = key.split(".", 1)[1]
                changed = (requested.get("cost") or {}).get(sub) != (parent.get("cost") or {}).get(sub)
            elif key.startswith("tools."):
                sub = key.split(".", 1)[1]
                changed = (sub in requested.get("tools", [])) != (sub in parent.get("tools", []))
            elif key == "prompt":
                changed = requested.get("prompt") != parent.get("prompt")
        rows.append({"key": key, "requested": requested_value, "effective": effective,
                     "adoption": adoption, "runtime": use,
                     "changed_vs_parent": changed,
                     "evidence": evidence or {}, "effectiveness": "not_assessed"})

    def adoption(key, actual):
        if not isinstance(requested, dict):
            return "unknown_requested"
        if key not in requested:
            return "default_or_unset"
        return "adopted" if requested[key] == actual else "adjusted_or_removed"

    # Hashes/lengths only: role-authored prompt prose must not ride into P->E feedback.
    def prompt_id(value):
        return {"sha256": fingerprint(value), "chars": len(value)} if isinstance(value, str) else None
    prompt = (persisted or {}).get("prompt")
    matches = [n for n, text in inputs if isinstance(prompt, str) and prompt and prompt in text]
    add("prompt", prompt_id((requested or {}).get("prompt")), prompt_id(prompt),
        adoption=adoption("prompt", prompt) if persisted is not None else "unknown_persisted",
        use="text_observed" if matches else "unobserved" if inputs and prompt else "unknown",
        evidence={"input_records_matched": len(matches), "lines": matches[:3],
                  "changed_vs_parent": (parent.get("prompt") != prompt if parent is not None else None),
                  "stage": "archived_input_before_possible_CM"})

    tools = meta.get("toolset_report") or {}
    assembled = {_name(n) for n in tools.get("selected_assembled", [])}
    # The legacy load file is last-writer evidence, not per-step coverage.
    load = tools.get("load") or {}
    loaded = {_name(n) for n in load.get("loaded", [])}
    req_tools = (requested or {}).get("tools", [])
    effective_tools = (persisted or {}).get("tools", [])
    for name in sorted(set(req_tools) | set(effective_tools) | set((parent or {}).get("tools", []))):
        normal = _name(name)
        visible = [(n, r) for n, r in runtime if normal in r.get("loaded_tools", [])]
        failures = [r for r in load.get("failed", [])
                    if _name(r.get("file") or r.get("name") or "") == normal]
        add(f"tools.{name}", name in req_tools if requested is not None else None,
            name in effective_tools if persisted is not None else None,
            adoption=("unknown_persisted" if persisted is None else "unknown_requested" if requested is None
                      else "adopted" if (name in req_tools) == (name in effective_tools) else "adjusted_or_removed"),
            use="call_observed" if calls.get(normal) else "available_observed" if visible
                else "not_available_in_observed_chats" if runtime else
                "load_failure_observed" if failures else
                "available_in_load_snapshot" if normal in loaded else "unknown",
            evidence={"assembled": normal in assembled if "selected_assembled" in tools else None,
                      "loaded_in_snapshot": normal in loaded if "loaded" in load else None,
                      "runtime_records_available": len(visible), "call_records": calls.get(normal, 0),
                      "load_failures": failures,
                      "assembly_skips": [r for r in tools.get("skipped", []) if _name(r.get("name", "")) == normal],
                      "lines": [n for n, _ in visible[:3]]})

    cost = meta.get("cost_keys") or {}
    effective_cost = cost.get("effective") or {}
    requested_cost = (requested or {}).get("cost") or {}
    fields = {"per_question_token_budget": "max_total_tokens",
              "per_question_max_tool_calls": "max_tool_calls"}
    for key in sorted(set(requested_cost) | set(effective_cost)):
        actual = effective_cost.get(key)
        observed = [(n, r[fields[key]]) for n, r in runtime if key in fields and fields[key] in r]
        matching = sum(value == actual for _, value in observed)
        stop_kind = {"per_question_token_budget": "token_budget_stop",
                     "per_question_max_tool_calls": "tool_budget_stop"}.get(key)
        stop_lines = [n for n, r in stops if r["kind"] == stop_kind and r.get("budget") == actual]
        use = ("observed_matching" if matching == len(observed) else
               "observed_mixed" if matching else "observed_different") if observed else "unknown"
        add(f"cost.{key}", requested_cost.get(key), actual,
            adoption=("unknown_effective" if key not in effective_cost else
                      "unknown_requested" if requested is None else
                      "default_or_unset" if key not in requested_cost else
                      "adopted" if requested_cost[key] == actual else "clamped_or_overridden"),
            use=use, evidence={"runtime_records": len(observed), "matching_records": matching,
                              "persisted_value": ((persisted or {}).get("cost") or {}).get(key),
                              "lines": [n for n, _ in observed[:3]],
                              "observed_values": list(dict.fromkeys(v for _, v in observed))[:8],
                              "budget_stop_records": len(stop_lines), "budget_stop_lines": stop_lines[:3],
                              "clamped": [r for r in cost.get("clamped", []) if r.get("key") == key],
                              "domain_budget": cost.get("domain_budget_injected"),
                              "note": "Repair chats can have different budgets; usage need not change."})

    report = _read(meta.get("report_path")) or {}
    history = [r["history_observation"] for r in report.get("episodes", [])
               if isinstance(r.get("history_observation"), dict)]
    if history or any(k in (requested or {}) or k in ((requested or {}).get("params") or {})
                      for k in ("history_messages", "history_max_chars")):
        configurations = []
        for item in history:
            config = {k: item.get(k) for k in ("history_messages", "history_steps", "history_max_chars")}
            if config not in configurations:
                configurations.append(config)
        rendered = [step for item in history for step in item.get("steps", [])]
        add("harness.history", {k: (requested or {}).get(k, ((requested or {}).get("params") or {}).get(k))
                                for k in ("history_messages", "history_max_chars")}, configurations,
            adoption="framework_owned_not_design_key",
            use="render_observed" if rendered else "unknown",
            evidence={"episodes_with_observation": len(history), "steps_observed": len(rendered),
                      "episodes_without_observation": len(report.get("episodes", [])) - len(history),
                      "nonempty_steps": sum(s["rendered_chars"] > 0 for s in rendered),
                      "max_rendered_chars": max((s["rendered_chars"] for s in rendered), default=None),
                      "stage": "harness_inputs_before_task_forward",
                      "note": "Design keys of the same name do not configure the harness. "
                              "Custom source consumers are not assessed; truncation suffix may exceed cap."})
    unsupported = sorted(k for k in (requested or {}) if k not in
                         {"prompt", "tools", "cost", "history_messages", "history_max_chars"}
                         and (parent is None or requested[k] != parent.get(k)))
    return {"version": 1, "coverage": coverage, "malformed_records": malformed,
            "unmapped_design_keys": unsupported,
            "input_records": len(inputs), "runtime_records": len(runtime), "checks": rows,
            "evidence_paths": {"trajectory": str(trajectory_path), "design": meta.get("design_path"),
                               "report": meta.get("report_path")},
            "effectiveness": "not_assessed", "limitation":
            "Adoption, runtime observation and effectiveness are separate. No usage delta is required. "
            "Missing evidence is unknown; archived inputs do not prove final post-CM delivery."}


def summary(report, limit=12):
    checks = report.get("checks", [])
    # Put adjusted/unobserved entries first; cap role-input size independently of disk detail.
    ordered = sorted(checks, key=lambda r: (r.get("changed_vs_parent") is not True,
                                          r["adoption"] in ("adopted", "default_or_unset"), r["key"]))
    return {"version": report.get("version"), "coverage": report.get("coverage"),
            "effectiveness": "not_assessed", "checks_total": len(checks),
            "checks_omitted": max(0, len(checks) - limit),
            "unmapped_design_keys": report.get("unmapped_design_keys", []),
            "checks": [{k: r[k] for k in ("key", "adoption", "runtime", "requested", "effective",
                                         "changed_vs_parent")} for r in ordered[:limit]]}
