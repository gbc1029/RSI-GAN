"""Run offline Balrog alignment and IMO compatibility regressions. No API or rollout."""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
SUITES = (
    "test_balrog_challenge_alignment", "test_balrog_babyai_support",
    "test_challenge_merge_compat", "test_challenge_response", "test_task_pair_val",
    "test_challenge_ledger", "test_submit_challenge", "test_challenge_metrics",
    "test_challenge_fitness", "test_challenge_hardcoding", "test_task_broker",
    "test_patch_overlap", "test_challenge_protocol3", "test_challenge_credit",
    "test_challenge_model_policy", "test_imo_challenge_adjudicator_prompt",
    "test_imo_challenge_adjudication", "test_challenge_adjudicator_runtime",
    "test_challenge_packaging", "test_challenge_replay", "test_imo_challenge_report",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT.parent / (
        "balrog-challenge-check-" + datetime.now().strftime("%Y%m%d-%H%M%S")))
    args = parser.parse_args()
    output = args.output.resolve()
    if output == ROOT or ROOT in output.parents:
        parser.error("output must be outside the source checkout")
    output.mkdir(parents=True, exist_ok=False)
    env = dict(os.environ, GAN_SECURE_MODE="1", PYTHON_DOTENV_DISABLED="1",
               PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=os.pathsep.join((str(ROOT), str(ROOT / "tests"))))
    # These suites never need credentials or a configured upstream endpoint.
    for name in list(env):
        if (name in {"OPENAI_API_KEY", "OPENAI_API_BASE", "OPENAI_BASE_URL", "GIT_CONFIG_COUNT"}
                or name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))):
            env.pop(name)
    results = []
    for suite in SUITES:
        scratch = output / suite
        scratch.mkdir()
        result = subprocess.run([sys.executable, "-B", "-m", "unittest", "-v", suite],
                                cwd=scratch, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        (output / (suite + ".log")).write_text(result.stdout, encoding="utf-8")
        results.append({"suite": suite, "exit_code": result.returncode})
        print(suite, "PASS" if result.returncode == 0 else "FAIL", flush=True)
    passed = all(row["exit_code"] == 0 for row in results)
    (output / "CHECKS.json").write_text(json.dumps({
        "all_passed": passed, "suites": results,
        "real_api_tested": False, "environment_rollout_tested": False,
        "proxy_test_included": False,
    }, indent=2), encoding="utf-8")
    print("BALROG OFFLINE CHECKS:", "PASSED" if passed else "FAILED")
    print("Results:", output)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
