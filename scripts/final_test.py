#!/usr/bin/env python3
"""Prepare or run an independent, fixed-seed Balrog final test.

Prepare after evolution analysis. Run from the repository's normal sudo
deployment so the existing task sandbox and scoped LLM proxy are used.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import sys

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


def _load_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError(f"expected a JSON object: {path}")
    return value


def _separate_paths(evolution_run: str, final_output: str) -> None:
    evolution = os.path.realpath(os.path.abspath(evolution_run))
    target = os.path.realpath(os.path.abspath(final_output))
    try:
        common = os.path.commonpath([evolution, target])
    except ValueError:
        return
    if common in (evolution, target):
        raise ValueError(
            "final-test output and evolution run must be separate, non-nested directories")


def prepare(args: argparse.Namespace) -> int:
    from gan.framework import incumbent
    from gan.framework.loader import load_registry, resolve_domain

    evolution_run = os.path.realpath(os.path.abspath(args.evolution_run))
    output_dir = os.path.realpath(os.path.abspath(args.output_dir))
    _separate_paths(evolution_run, output_dir)
    seed_path = os.path.join(evolution_run, "ckpt", "sample_seed.json")
    evolution_seed = _load_json(seed_path)
    domain = str(evolution_seed.get("domain") or "")
    if not domain:
        raise ValueError("evolution sample_seed.json has no domain")
    domain_cfg = resolve_domain(load_registry(), domain) or {}
    tasks = [str(task) for task in (domain_cfg.get("episode_tasks") or [])]
    if not tasks:
        raise ValueError("final-test preparation currently requires a Balrog episode domain")
    if list(evolution_seed.get("episode_tasks") or []) != tasks:
        raise ValueError("evolution seed task list does not match domains.yaml")
    supernode, selection = incumbent.select_supernode(
        evolution_run, outer=args.outer)
    plan = incumbent.make_episode_plan(
        tasks, args.episodes_per_task, args.seed,
        reserved_ids=incumbent.collect_evolution_episode_ids(evolution_run))
    manifest_path = os.path.join(output_dir, "final_test_manifest.json")
    if os.path.exists(manifest_path):
        raise FileExistsError(f"refusing to overwrite {manifest_path}")
    if os.path.isdir(output_dir) and os.listdir(output_dir):
        raise FileExistsError(f"final-test output directory is not empty: {output_dir}")
    os.makedirs(output_dir, exist_ok=True)
    manifest = {
        "version": 1,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
        "repo_root": REPO_ROOT,
        "evolution_run": evolution_run,
        "domain": domain,
        "subset": str(evolution_seed.get("subset") or ""),
        "selection": selection,
        "selected": supernode,
        "final_test": plan,
        "policy": {
            "separate_output_directory": True,
            "final_scores_feed_evolution": False,
            "selection_uses_final_scores": False,
        },
    }
    incumbent.write_json_atomic(manifest_path, manifest)
    print(f"Prepared final test: {manifest_path}")
    print(f"Selected complete supernode outer={selection['selected_outer']} "
          f"via {selection['policy']}")
    print(f"Fresh episodes: {len(plan['episode_ids'])} "
          f"({plan['episodes_per_task']} per task), seed={plan['base_seed']}")
    print("Review the manifest, then run: python scripts/final_test.py run --manifest "
          f"\"{manifest_path}\"")
    return 0


def run(args: argparse.Namespace) -> int:
    manifest_path = os.path.realpath(os.path.abspath(args.manifest))
    output_dir = os.path.dirname(manifest_path)
    manifest = _load_json(manifest_path)
    if int(manifest.get("version") or 0) != 1:
        raise ValueError("unsupported final-test manifest version")
    if os.path.isdir(os.path.join(output_dir, "ckpt")):
        raise FileExistsError(
            "final-test output already has a ckpt directory; use a new prepared run")
    _separate_paths(str(manifest["evolution_run"]), output_dir)

    from gan.framework import incumbent
    from gan.framework.loader import load_registry, resolve_domain
    evolution_run = str(manifest["evolution_run"])
    outer = int((manifest.get("selection") or {}).get("selected_outer") or 0)
    selected, _selection = incumbent.select_supernode(evolution_run, outer=outer)
    if selected != manifest.get("selected"):
        raise ValueError(
            "the selected supernode has changed since the final-test manifest was prepared")
    domain_cfg = resolve_domain(load_registry(), str(manifest["domain"])) or {}
    plan = manifest.get("final_test") or {}
    expected_ids = incumbent.episode_ids(
        list(plan.get("tasks") or []), int(plan.get("episodes_per_task") or 0),
        int(plan.get("base_seed")),
        reserved_ids=incumbent.collect_evolution_episode_ids(evolution_run))
    if expected_ids != [str(value) for value in (plan.get("episode_ids") or [])]:
        raise ValueError("final-test episode IDs do not match the frozen seed recipe")
    if list(plan.get("tasks") or []) != [
            str(task) for task in (domain_cfg.get("episode_tasks") or [])]:
        raise ValueError("final-test task list no longer matches domains.yaml")

    from gan.driver import run_gan_driver

    run_gan_driver(
        repo_root=str(manifest.get("repo_root") or REPO_ROOT),
        output_dir=output_dir,
        domains=[str(manifest["domain"])],
        subset=str(manifest.get("subset") or ""),
        num_samples=int(manifest["final_test"]["episodes_per_task"]),
        cfg_overrides={"loop": {"code_layout": str(
            manifest["selected"].get("code_layout") or "single")}},
        final_test_manifest=manifest_path,
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    prepare_parser = modes.add_parser("prepare", help="freeze one incumbent and fresh episode ids")
    prepare_parser.add_argument("--evolution-run", required=True)
    prepare_parser.add_argument("--output-dir", required=True)
    prepare_parser.add_argument("--outer", type=int,
                                help="select this complete supernode; default: best MOME elite")
    prepare_parser.add_argument("--episodes-per-task", type=int, default=20)
    prepare_parser.add_argument("--seed", type=int,
                                help="set the independent final seed; reuse it to pair candidates")
    run_parser = modes.add_parser("run", help="run the frozen plan in its own sandboxed directory")
    run_parser.add_argument("--manifest", required=True)
    args = parser.parse_args()
    if args.mode == "prepare":
        if args.episodes_per_task < 1:
            parser.error("--episodes-per-task must be positive")
        if args.seed is not None and args.seed < 0:
            parser.error("--seed must be non-negative")
        return prepare(args)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
