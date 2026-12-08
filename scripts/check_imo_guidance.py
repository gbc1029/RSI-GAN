"""Credential-free G2/R2 regression and optional installed proofgrader verification."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SUITES = (
    "test_imo_guidance_defaults.py", "test_proof_rules_planner.py",
    "test_task_proof_review.py", "test_task_rulepacks.py", "test_task_agent_length_repair.py",
    "test_challenge_response.py", "test_challenge_protocol3.py", "test_challenge_hardcoding.py",
    "test_challenge_credit.py", "test_challenge_model_policy.py", "test_challenge_packaging.py",
    "test_challenge_merge_compat.py",
    "test_challenge_adjudicator_runtime.py", "test_imo_challenge_adjudication.py",
    "test_imo_challenge_adjudicator_prompt.py", "test_task_pair_val.py",
)


def installed_check():
    spec = importlib.util.find_spec("proofgrader")
    if spec is None or not spec.origin:
        raise RuntimeError("proofgrader is not installed in this interpreter")
    package = Path(spec.origin).resolve().parent
    prefix = Path(sys.prefix).resolve()
    if not package.is_relative_to(prefix):
        raise RuntimeError(
            "proofgrader is outside the trusted interpreter prefix: "
            f"package={package}; prefix={prefix}; executable={sys.executable}. "
            "Use the trusted interpreter with -I to exclude PYTHONPATH/user-site shadowing; "
            "do not bypass the prefix check.")
    sources = {
        "challenge_agent.py": "baselines/imo_grading/challenge_adjudicator.py",
        "task_agent.py": "baselines/imo_grading/proofautograder.py",
        "domains/imo/challenge_contract.py": "domains/imo/challenge_contract.py",
        "agent/llm.py": "agent/llm.py",
        "agent/llm_withtools.py": "agent/llm_withtools.py",
    }
    from domains.imo.setup_proofgrader_repo import _rewrite_imports_under
    from domains.imo.challenge_contract import PROTOCOL_VERSION
    from gan.framework.task_execution import _require_sandboxable_proofgrader
    _require_sandboxable_proofgrader("proofgrader.challenge_agent", trusted_prefix=sys.prefix,
                                   expected_protocol=PROTOCOL_VERSION)
    checks = []
    with tempfile.TemporaryDirectory() as root:
        for rel, source in sources.items():
            dest = Path(root) / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text((ROOT / source).read_text(encoding="utf-8"), encoding="utf-8")
        _rewrite_imports_under(Path(root))
        for rel in sources:
            expected = (Path(root) / rel).read_text(encoding="utf-8")
            actual = (package / rel).read_text(encoding="utf-8")
            if actual != expected:
                raise RuntimeError("installed proofgrader is stale: " + rel)
            checks.append({"file": rel, "sha256": hashlib.sha256(actual.encode()).hexdigest()})
    return {"prefix": str(prefix), "executable": sys.executable,
            "package": str(package), "files": checks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--installed", action="store_true", help="Check installed grader, without API calls")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    os.environ.update(PYTHONDONTWRITEBYTECODE="1", PYTHON_DOTENV_DISABLED="1",
                      GAN_SECURE_MODE="1", LITELLM_LOCAL_MODEL_COST_MAP="True")
    if args.installed:
        try:
            report = installed_check()
            good = True
            print("Trusted prefix:", report["prefix"])
            print("Installed proofgrader:", report["package"])
        except (RuntimeError, OSError) as exc:
            report = {"status": "failed", "error": str(exc),
                      "prefix": sys.prefix, "executable": sys.executable, "API_calls": 0}
            good = False
            print(str(exc), file=sys.stderr)
    else:
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH"))))
        results = []
        # Provider access is forbidden even if the invoking shell has credentials.
        code = ("import litellm,sys,unittest; "
                "from unittest.mock import patch; "
                "guard=patch.object(litellm,'completion',side_effect=AssertionError('offline_API_forbidden')); "
                "guard.start(); suite=unittest.defaultTestLoader.discover(sys.argv[1],pattern=sys.argv[2]); "
                "result=unittest.TextTestRunner(verbosity=2).run(suite); "
                "sys.exit(not result.wasSuccessful())")
        for pattern in SUITES:
            scratch = output / pattern.removesuffix(".py")
            scratch.mkdir()
            result = subprocess.run([sys.executable, "-B", "-c", code, str(ROOT / "tests"), pattern],
                                    cwd=scratch, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
            (output / (pattern + ".log")).write_text(result.stdout, encoding="utf-8")
            results.append({"suite": pattern, "exit_code": result.returncode})
            print(pattern, "PASS" if result.returncode == 0 else "FAIL", flush=True)
        report = {"suites": results, "API_calls": 0}
        good = all(r["exit_code"] == 0 for r in results)
    (output / "CHECKS.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("IMO GUIDANCE " + ("PASS" if good else "FAIL"), "API calls=0")
    print("IMO_GUIDANCE_CHECK_OUTPUT=" + str(output))
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(main())
