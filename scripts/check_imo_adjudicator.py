"""Offline judge checks, or a credential-free package staged for manual install."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def build_package(output):
    # Do not copy the repository wholesale: it may contain .env or datasets.
    package = output / "package"
    package.mkdir()
    for directory in ("agent", "utils"):
        for source in sorted((ROOT / directory).rglob("*.py")):
            if source.is_symlink():
                raise ValueError("symlink in package runtime sources")
            target = package / source.relative_to(ROOT)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    for source, name in [("baselines/imo_grading/proofautograder.py", "task_agent.py"),
                         ("baselines/imo_grading/challenge_adjudicator.py", "challenge_agent.py")]:
        shutil.copyfile(ROOT / source, package / name)
    from domains.imo.setup_proofgrader_repo import _packageize_proofgrader_repo
    _packageize_proofgrader_repo(str(package))
    print("Staged package:", package)
    print("No API credentials, datasets, git files, or original experiment files copied.")
    print("Manual install with the trusted run interpreter:")
    print(shlex.join([sys.executable, "-I", "-m", "pip", "--isolated", "install",
                      "--prefix", sys.prefix, "--no-deps", "--no-build-isolation",
                      "--force-reinstall", str(package)]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--build-package", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    if args.build_package:
        build_package(output)
        return 0
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHON_DOTENV_DISABLED="1", GAN_SECURE_MODE="1")
    env["PYTHONPATH"] = str(ROOT)
    patterns = ["test_challenge_protocol3.py", "test_challenge_credit.py", "test_challenge_model_policy.py",
                "test_imo_challenge_adjudicator_prompt.py", "test_imo_challenge_adjudication.py",
                "test_task_broker.py", "test_challenge_adjudicator_runtime.py",
                "test_challenge_packaging.py", "test_challenge_replay.py", "test_llm_proxy.py",
                "test_challenge_metrics.py", "test_challenge_fitness.py", "test_task_pair_val.py",
                "test_challenge_hardcoding.py", "test_challenge_ledger.py", "test_imo_challenge_report.py"]
    results = []
    for pattern in patterns:
        scratch = output / pattern.removesuffix(".py")
        scratch.mkdir()
        result = subprocess.run(
            [sys.executable, "-B", "-m", "unittest", "discover", "-s", str(ROOT / "tests"),
             "-p", pattern, "-v"], cwd=scratch, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        (output / (pattern + ".log")).write_text(result.stdout, encoding="utf-8")
        results.append({"suite": pattern, "exit_code": result.returncode})
        print(pattern, "PASS" if result.returncode == 0 else "FAIL", flush=True)
    tool_regression = ROOT / "scripts/local/run_tool_regression.py"
    if tool_regression.exists():
        result = subprocess.run([sys.executable, "-B", str(tool_regression)], cwd=ROOT, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace")
        (output / "tool_regression.log").write_text(result.stdout, encoding="utf-8")
        results.append({"suite": "tool_regression", "exit_code": result.returncode})
    report = {"suites": results, "tool_regression_available": tool_regression.exists(),
              "all_passed": all(r["exit_code"] == 0 for r in results),
              "real_api_tested": False}
    (output / "CHECKS.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("Offline checks:", "PASS" if report["all_passed"] else "FAIL")
    return 0 if report["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
