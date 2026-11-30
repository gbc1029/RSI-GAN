"""Task execution (FRAMEWORK, frozen).

Design persistence + harness glue for one task-agent generation, moved out of
``gan/task_runner.py`` so the execution/measurement path is part of the frozen
framework. Role agents must not modify how a design is persisted or how the
domain harness/report is invoked.

Responsibilities:
- persist the task design snapshot (``DesignStore``);
- assemble the task toolset and runtime env (GAN_TASK_*);
- prepare the run dir (copy repo + apply patch when a deep change was requested);
- prepare questions-only input and parent-owned ground truth;
- invoke ``domains.harness`` and score its predictions in the parent process;
- read the report and compute the objective ``report_summary``
  (contract / coverage facts — NOT an evaluator finding).
"""
from __future__ import annotations

import ast
import hashlib
import importlib
import importlib.util
import json
import math
import os
import random
from collections import Counter
from pathlib import PurePosixPath
import shutil
import stat
import subprocess
import sys
import threading
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from gan.design.store import DesignStore
from gan.framework import defect_lines
from gan.framework.sandbox_etc import SANDBOX_HOSTNAME, validate_sandbox_etc
from gan.patch import apply_patch
from gan.tools.assembly import assemble_tools_dir_reported
from utils.episode_seed import (
    ANCHOR_KIND,
    EPISODE_RULE,
    EVAL_KIND,
    derive_episode_seed,
    episode_id,
    split_episode_id,
)

_PY_IGNORE = shutil.ignore_patterns(".env", "__pycache__", "*.pyc")
# Benchmark labels / heavy assets must NOT be present in a task run (leakage
# isolation). The parent harness reads labels from an explicit CLI path that is
# never forwarded to the sandboxed task worker.
_DOMAIN_IGNORE = shutil.ignore_patterns(
    "dataset*.csv", "*bench*.csv", "polyglot-benchmark", "SWE-bench",
    "saved", "predictions", "logs", ".env", "__pycache__", "*.pyc",
)
# Allowlist of what a task run actually needs (never copy the whole repo).
_RUNTIME_FILES = ["task_agent.py"]
_RUNTIME_DIRS = ["agent", "utils"]
# NOTE: no gan/ copy. The one framework-dependent component (write_file)
# imports its frozen write primitive from the BASE layer
# (``agent.sandbox_write``), and ``agent``/``utils`` are copied for every
# domain -- so the sandbox needs no per-domain framework condition and no
# framework bytes beyond the base runtime it already gets.
_HARNESS_FILES = [
    "domains/__init__.py",
    "domains/harness.py",
    "domains/report.py",
    "domains/task_worker.py",
]
_PARENT_SCORED_DOMAINS = {
    "paper_review", "search_arena", "imo_grading", "polyglot",
}
_SANDBOXED_BALROG_DOMAINS = {"balrog_babyai", "balrog_babaisai"}
# Balrog domains the UPSTREAM config names but this framework does NOT wire.
# ``domains/balrog/config/config.yaml`` declares minihack/nle/crafter/textworld
# tasks and ``domains/harness.py``'s argparse still accepts them, but nothing
# else exists: no entry in ``_SANDBOXED_BALROG_MODULES`` (so the harness would
# fall back to the IN-PROCESS ``AgentFactory`` -- no bwrap nesting, no scoped
# proxy token), no ``domains.yaml`` section (task_brief / episode_tasks /
# budgets), and no installer path. That silent downgrade violates the
# "capability = existence" axiom, so they are REFUSED fail-closed by
# ``domain_runnable_error`` until they are wired for real.
_UNWIRED_BALROG_DOMAINS = ("balrog_minihack", "balrog_nle", "balrog_crafter",
                           "balrog_textworld")
_SANDBOXED_HARNESS_DOMAINS = _SANDBOXED_BALROG_DOMAINS | {
    "imo_proof", "imo_proof_grading", "imo_challenge_adjudication",
}
_SANDBOX_USER_ENV = "GAN_TASK_SANDBOX_USER"
_SANDBOX_PROFILE_KEYS = {
    "enabled", "disabled_reason", "network", "gpu", "read_only_assets",
}

_TASK_ENV_NAMES = {
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "PYTHONDONTWRITEBYTECODE", "PYTHONPATH",
    "GAN_TASK_DESIGN", "GAN_TASK_TOOLS_DIR", "GAN_TOOLS_LOAD_REPORT",
    "GAN_TASK_KNOWLEDGE_DIR", "GAN_TASK_BRIEF",
    # framework-owned output contract (F4/C1): derived from domains.yaml's
    # output_contract / the domain's prediction source — read-only for the child.
    # MIRROR RULE: this is the SOURCE whitelist of the child env chain; every
    # GAN_* key added here must be mirrored into BOTH child-side hops or it
    # dies silently at that filter (domains/harness.py and domains/task_worker.py
    # each carry their own _TASK_ENV_NAMES). Observed live: the contract never
    # reached the TaskAgent (field audit smoke_1030_204345). Guard:
    # scripts/local/test_task_env_mirror.py
    "GAN_RESPONSE_CONTRACT",
    # context-management snapshot (docs/10 §11 D2): the frozen seam core and
    # the selected policy component live under .gan_runtime/cm (no gan/ bind);
    # GAN_CM_EVENTS is the child's seam-audit sidecar (rw bind, §11.5)
    "GAN_CM_CORE", "GAN_CM_POLICY", "GAN_CM_ASSEMBLY",
                      "GAN_CM_EVENTS",
    "GAN_SECURE_MODE", "PYTHON_DOTENV_DISABLED",
    # timeout plumbing (consumers: domains/harness.py QUESTION_TIMEOUT,
    # agent/llm.py per-call client budget)
    "GAN_QUESTION_TIMEOUT_S", "GAN_LLM_TIMEOUT_S",
    # litellm offline cost map (no github egress; set by run_gan.py)
    "LITELLM_LOCAL_MODEL_COST_MAP",
}
_TASK_PARENT_ENV_NAMES = _TASK_ENV_NAMES | {
    "GAN_LLM_PROXY_UNIX", "GAN_TASK_BROKER_UNIX", "GAN_TASK_BROKER_OUTER",
}

def _task_safe_env(base_env: Dict[str, str]) -> Dict[str, str]:
    """Keep only non-secret runtime configuration for the task child."""
    return {key: value for key, value in base_env.items()
            if key in _TASK_ENV_NAMES or key.startswith("LC_")}

def _task_parent_env(base_env: Dict[str, str]) -> Dict[str, str]:
    """Keep framework-only proxy metadata for the trusted harness parent."""
    return {key: value for key, value in base_env.items()
            if key in _TASK_PARENT_ENV_NAMES or key.startswith("LC_")}


def _child_path_with_venv_bin(env: Dict[str, str], venv_prefix: str) -> str:
    """Prepend the bound venv ``bin`` dir so bare ``python`` resolves inside
    the task sandbox.

    The driver runs the venv interpreter WITHOUT activating it, so the
    inherited PATH lacked the venv bin and agents kept hitting
    ``python: command not found`` (docs/18 §7).  ``venv_prefix`` is the SAME
    prefix the sandbox binds (driver's ``python_prefix`` = realpath(sys.prefix)),
    so the prepended dir is guaranteed visible inside the sandbox.

    Value-only change: no new env channel, no process-global os.environ swap.
    No-op when the prefix carries no real ``python`` (system-python driver)
    or the dir is already on PATH.
    """
    bin_dir = os.path.join(venv_prefix, "bin")
    current = env.get("PATH", "")
    if not os.path.isdir(bin_dir):
        return current
    if not os.path.exists(os.path.join(bin_dir, "python")):
        return current
    parts = [p for p in current.split(os.pathsep) if p]
    if bin_dir in parts:
        return current
    return os.pathsep.join([bin_dir] + parts)


def validate_domain_sandbox_profile(
    domain: str,
    profile: Any,
    repo_root: str,
) -> Dict[str, Any]:
    """Validate and canonicalize the trusted per-domain harness policy."""
    if not isinstance(profile, dict):
        raise RuntimeError(f"domain {domain!r} has no sandbox profile")
    unknown = set(profile) - _SANDBOX_PROFILE_KEYS
    missing = _SANDBOX_PROFILE_KEYS - set(profile)
    if unknown or missing:
        raise RuntimeError(
            f"domain {domain!r} has invalid sandbox profile fields "
            f"(unknown={sorted(unknown)}, missing={sorted(missing)})"
        )
    if not isinstance(profile["enabled"], bool):
        raise RuntimeError(f"domain {domain!r} sandbox enabled must be boolean")
    reason = profile["disabled_reason"]
    if reason is not None and not isinstance(reason, str):
        raise RuntimeError(f"domain {domain!r} sandbox disabled_reason must be text or null")
    if profile["network"] != "none":
        raise RuntimeError(f"domain {domain!r} sandbox network must be 'none'")
    if profile["gpu"] not in {"none", "wsl_cuda"}:
        raise RuntimeError(f"domain {domain!r} sandbox gpu mode is unsupported")
    assets = profile["read_only_assets"]
    if not isinstance(assets, list) or any(not isinstance(item, str) for item in assets):
        raise RuntimeError(f"domain {domain!r} sandbox read_only_assets must be a string list")

    root = os.path.realpath(os.path.abspath(repo_root))
    resolved_assets: List[str] = []
    for relative in assets:
        posix_path = PurePosixPath(relative)
        if (not relative or "\\" in relative or posix_path.is_absolute() or
                any(part in {"", ".", ".."} for part in posix_path.parts)):
            raise RuntimeError(
                f"domain {domain!r} has unsafe sandbox asset path: {relative!r}"
            )
        candidate = root
        for part in posix_path.parts:
            candidate = os.path.join(candidate, part)
            if os.path.islink(candidate):
                raise RuntimeError(
                    f"domain {domain!r} sandbox asset contains a symlink: {relative!r}"
                )
        resolved = os.path.realpath(candidate)
        try:
            contained = os.path.commonpath([root, resolved]) == root
        except ValueError:
            contained = False
        if not contained or resolved == root or not os.path.exists(resolved):
            raise RuntimeError(
                f"domain {domain!r} sandbox asset is missing or escapes repo_root: "
                f"{relative!r}"
            )
        if resolved in resolved_assets:
            raise RuntimeError(f"domain {domain!r} sandbox asset is duplicated: {relative!r}")
        resolved_assets.append(resolved)

    if not profile["enabled"]:
        detail = (reason or "no reason supplied").strip()
        raise RuntimeError(f"domain {domain!r} sandbox profile is disabled: {detail}")
    if profile["gpu"] != "none":
        raise RuntimeError(
            f"domain {domain!r} requests {profile['gpu']!r}, but GPU sandbox exposure "
            "is not configured or verified"
        )
    return {
        "network": "none",
        "gpu": "none",
        "read_only_assets": resolved_assets,
    }



# Keep this probe deliberately small. It runs under the exact credentials and
# interpreter used for the sandboxed harness, so an inaccessible venv or conda
# prefix is reported before Python emits an opaque init_fs_encoding error.
_SANDBOX_RUNTIME_PREFLIGHT = r"""
import errno
import json
import os
import sys

expected_euid = int(sys.argv[1])
expected_egid = int(sys.argv[2])
run_dir = sys.argv[3]
output_dir = sys.argv[4]
run_read_only = sys.argv[5] == "1"
errors = []
if os.geteuid() != expected_euid:
    errors.append("euid=%s (expected %s)" % (os.geteuid(), expected_euid))
if os.getegid() != expected_egid:
    errors.append("egid=%s (expected %s)" % (os.getegid(), expected_egid))

no_new_privs = None
capability_names = ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")
capabilities = {name: None for name in capability_names}
try:
    with open("/proc/self/status", encoding="ascii") as status_file:
        for line in status_file:
            if line.startswith("NoNewPrivs:"):
                no_new_privs = line.split(":", 1)[1].strip()
            else:
                name = line.split(":", 1)[0]
                if name in capabilities:
                    capabilities[name] = line.split(":", 1)[1].strip()
except OSError as exc:
    errors.append("cannot read /proc/self/status: %s" % exc)
if no_new_privs != "1":
    errors.append("NoNewPrivs=%s (expected 1)" % no_new_privs)
for name, value in capabilities.items():
    try:
        capability_value = int(value or "-1", 16)
    except ValueError:
        capability_value = -1
    if capability_value != 0:
        errors.append("%s=%s (expected 0)" % (name, value))

try:
    import encodings  # noqa: F401
except Exception as exc:
    errors.append("cannot import encodings: %s" % exc)

if not os.path.isabs(sys.executable):
    errors.append("sys.executable is not absolute: %s" % sys.executable)
elif not os.path.isfile(sys.executable) or not os.access(sys.executable, os.X_OK):
    errors.append("sys.executable is not executable: %s" % sys.executable)

if not sys.prefix or not os.path.isdir(sys.prefix):
    errors.append("sys.prefix is not a directory: %s" % sys.prefix)
elif not os.access(sys.prefix, os.R_OK | os.X_OK):
    errors.append("sys.prefix is not accessible: %s" % sys.prefix)

if not os.path.isdir(run_dir) or not os.access(run_dir, os.R_OK | os.X_OK):
    errors.append("run directory is not readable/traversable: %s" % run_dir)
elif run_read_only:
    read_only_probe = os.path.join(run_dir, ".gan_ro_probe_%s" % os.getpid())
    try:
        probe_fd = os.open(read_only_probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM, errno.EROFS):
            errors.append("unexpected run-directory write failure: %s" % exc)
    else:
        os.close(probe_fd)
        os.unlink(read_only_probe)
        errors.append("run directory is writable inside the harness sandbox")
if not os.path.isdir(output_dir) or not os.access(output_dir, os.R_OK | os.W_OK | os.X_OK):
    errors.append("output directory is not readable/writable/traversable: %s" % output_dir)
else:
    probe_path = os.path.join(output_dir, ".gan_acl_probe_%s" % os.getpid())
    try:
        probe_fd = os.open(probe_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(probe_fd)
        os.unlink(probe_path)
    except OSError as exc:
        errors.append("cannot create output ACL probe: %s" % exc)

print(json.dumps({
    "euid": os.geteuid(),
    "egid": os.getegid(),
    "no_new_privs": no_new_privs,
    "cap_eff": capabilities["CapEff"],
    "capabilities": capabilities,
    "executable": sys.executable,
    "prefix": sys.prefix,
    "errors": errors,
}, sort_keys=True))
raise SystemExit(1 if errors else 0)
"""


def heal_design_keys(config: Dict[str, Any], role: str,
                     code_root: Optional[str]) -> List[Dict[str, str]]:
    """Strip dynamic config keys not declared by the committed schema catalog."""
    if not isinstance(config, dict) or role not in ("task", "planner", "evaluator"):
        return []
    from gan.design.schema import allowed_keys
    from gan.framework import cost_keys as _ck
    known = allowed_keys(role, code_root=code_root)
    stripped = []
    for key in list(config):
        if _ck.is_reserved_slot(key):
            # Belt and braces (docs/10 §10.3 判据 2): the reserved cost slot
            # survives the heal EVEN IF the schema declaration is ever missing
            # — the authority is the frozen cost_keys table, not this catalog.
            # A non-object slot is still removed (nothing consumable in it).
            if not isinstance(config[key], dict):
                stripped.append({"name": str(key), "reason": "cost slot must be an object"})
                del config[key]
            continue
        if key not in known:
            stripped.append({"name": str(key), "reason": "not declared in schema"})
            del config[key]
    return stripped


# -- design persistence -----------------------------------------------------
def persist_design(design_store: DesignStore, config: Dict[str, Any], genid: Any) -> str:
    return design_store.save(config or {}, "task", node_id=genid)


# --- context-management snapshot (docs/10 §11, D2/D13) ----------------------

# The frozen seam core copied verbatim into the sandbox. Copies only exist at
# materialization time (per-generation snapshot, knowledge-base mechanism):
# the frozen semantics hold by COPY TIMING + the snapshot event's sha, and the
# source paths sit in the trust anchor (gan/framework/*) so no agent patch can
# rewrite what the next snapshot would copy.
_CM_CORE_FILES = ("__init__.py", "blocks.py", "ops.py", "session.py",
                  "assembly.py", "state.py", "failopen.py", "traj_index.py",
                  "faces.py")
# Agent-owned CM modules are delivered under FIXED names (cm_policy.py /
# cm_assembly.py) so the child env pins are static — the task broker builds
# the child env itself and cannot learn per-generation filenames. A design
# name that collides with a core stem would be OVERWRITING the frozen core
# in the snapshot dir, and ``ctx_`` is the tool identity contract: both are
# refused, never silently rewritten.
_CM_RESERVED_STEMS = ({os.path.splitext(f)[0] for f in _CM_CORE_FILES}
                      | {"cm_policy", "cm_assembly"})


def materialize_audit_chain(run_dir: str) -> Dict[str, Any]:
    """Deliver the frozen audit-chain module into a sandbox run directory."""
    report: Dict[str, Any] = {"audit_files": [], "skipped": []}
    source = os.path.join(os.path.dirname(__file__), "traj_chain.py")
    target = os.path.join(run_dir, ".gan_runtime", "traj_chain.py")
    if not os.path.isfile(source):
        report["skipped"].append({"file": "traj_chain.py",
                                  "reason": "missing in framework"})
        return report
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.copy2(source, target)
    with open(source, "rb") as stream:
        digest = hashlib.sha256(stream.read()).hexdigest()[:12]
    report["audit_files"].append({"file": "traj_chain.py",
                                  "sha256_12": digest})
    return report


def materialize_cm_snapshot(run_dir: str, config: Dict[str, Any],
                            code_root: Optional[str] = None
                            ) -> Dict[str, Any]:
    """Copy the frozen CM core (+ the agent-owned CM modules the task design
    NAMES) into ``<run_dir>/.gan_runtime/cm/`` and return the snapshot report.

    Pool-A delivery for the task child: the run dir has no ``gan/``; the
    snapshot imports as top-level ``cm`` and depends on stdlib only. The
    agent modules are NAMED SLOTS resolved against the CODE ROOT the
    child's patch was (or was not) applied to — the committed bytes the
    generation runs with (the run-dir copy itself has no gan/; there is no
    workspace dual provenance for the child):

    - ``cost.cm_assembly`` (non-passthrough modes): the agent-owned
      assembly, delivered as ``cm_assembly.py``; it REPLACES the cm_mode
      preset composition, failing open to it;
    - ``cost.cm_policy`` (custom mode): the agent-owned policy, delivered
      as ``cm_policy.py``. Selection is BY NAME only; the sort-first scan
      survives as the loudly-annotated legacy path for unnamed designs
      (``policy_selection: "legacy_sort_first"``) — under sort order, adding
      a second candidate file silently changes which one runs.

    Every refusal lands in ``skipped`` with a reason — a named module that
    cannot be delivered is a LOUD delivery gap, never a silent fallback."""
    report: Dict[str, Any] = {"core_files": [], "policy": None, "skipped": [],
                              "assembly": None, "policy_selection": None,
                              "audit_files": []}
    # The sandbox has no ``gan/`` package, so the harness imports this frozen
    # stdlib-only module from its staged runtime directory.
    audit_report = materialize_audit_chain(run_dir)
    report["audit_files"].extend(audit_report["audit_files"])
    report["skipped"].extend(audit_report["skipped"])
    core_src = os.path.join(os.path.dirname(__file__), "cm")
    dst_root = os.path.join(run_dir, ".gan_runtime", "cm")
    os.makedirs(dst_root, exist_ok=True)
    import hashlib
    for name in _CM_CORE_FILES:
        src = os.path.join(core_src, name)
        if not os.path.isfile(src):
            report["skipped"].append({"file": name, "reason": "missing in framework"})
            continue
        shutil.copy2(src, os.path.join(dst_root, name))
        with open(src, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()[:12]
        report["core_files"].append({"file": name, "sha12": digest})

    cost = (config.get("cost") or {}) if isinstance(config, dict) else {}
    mode = cost.get("cm_mode")
    if mode not in ("slice", "compact_conservative", "custom"):
        # passthrough is the identity posture: no agent CM code is executed,
        # so none is delivered — but a NAMED assembly under passthrough is a
        # design claim that must stay visible (the session would ignore it).
        asm = cost.get("cm_assembly")
        if isinstance(asm, str) and asm.strip():
            report["skipped"].append({
                "file": asm.strip(),
                "reason": "passthrough is the identity posture; the named "
                          "assembly is not delivered and would be ignored"})
        return report

    from gan.framework.cm.failopen import policy_violations

    def _deliver(stem: str, kind: str) -> Optional[str]:
        """Gate + copy ONE named agent CM module under its fixed delivery
        name. Returns the delivery filename, or None with a skipped entry."""
        if stem in _CM_RESERVED_STEMS or stem.startswith("ctx_"):
            report["skipped"].append({
                "file": stem,
                "reason": (f"named {kind} refused: reserved name (core stem "
                           "or ctx_ tool identity)")})
            return None
        src = os.path.join(code_root, "gan", "components", "task", "cm",
                           stem + ".py") if code_root else None
        if not src or not os.path.isfile(src):
            report["skipped"].append({
                "file": stem,
                "reason": (f"named {kind} module missing in "
                           "gan/components/task/cm/ (no code root)"
                           if not code_root else
                           f"named {kind} module missing in "
                           "gan/components/task/cm/")})
            return None
        problems = policy_violations(src)
        if problems:
            report["skipped"].append({
                "file": stem,
                "reason": f"{kind} refused by AST gate: " + "; ".join(problems)[:160]})
            return None
        delivery = "cm_assembly.py" if kind == "assembly" else "cm_policy.py"
        shutil.copy2(src, os.path.join(dst_root, delivery))
        return delivery

    asm = cost.get("cm_assembly")
    if isinstance(asm, str) and asm.strip():
        if _deliver(asm.strip(), "assembly"):
            report["assembly"] = asm.strip()

    if mode == "custom":
        named = cost.get("cm_policy")
        if isinstance(named, str) and named.strip():
            if _deliver(named.strip(), "policy"):
                report["policy"] = named.strip()
                report["policy_selection"] = "named"
        else:
            # legacy path (unnamed design): the sort-first scan, loudly
            # annotated — under sort order adding a second candidate file
            # changes which one runs; the named slot prevents exactly that.
            policy_name = None
            if code_root:
                policy_dir = os.path.join(code_root, "gan", "components",
                                          "task", "cm")
                if os.path.isdir(policy_dir):
                    for fn in sorted(os.listdir(policy_dir)):
                        stem = os.path.splitext(fn)[0]
                        if fn.endswith(".py") and not fn.startswith("_") \
                                and fn != "__init__.py" \
                                and stem not in _CM_RESERVED_STEMS \
                                and not stem.startswith("ctx_"):
                            policy_name = fn
                            break
            if not policy_name:
                report["skipped"].append({"file": "policy",
                                          "reason": "custom mode has no policy component"})
                return report
            src = os.path.join(code_root, "gan", "components", "task", "cm",
                               policy_name)
            problems = policy_violations(src)
            if problems:
                report["skipped"].append({"file": policy_name,
                                          "reason": "policy refused by AST gate: "
                                                    + "; ".join(problems)[:160]})
                return report
            shutil.copy2(src, os.path.join(dst_root, "cm_policy.py"))
            report["policy"] = policy_name
            report["policy_selection"] = "legacy_sort_first"
    return report


def _cm_core_dir() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "cm")


def heal_design_slots(config: Dict[str, Any], role: str,
                      code_root: Optional[str]) -> List[Dict[str, str]]:
    """Strip slot names the committed tree cannot deliver.

    A design can reference a component that only exists in the session workspace
    (selected before the patch landed) or was inherited from a parent whose patch
    was rejected. Assembly resolves names against the **committed** tree, so a
    name that cannot resolve there is a dangling reference: the child silently
    loses the capability while the design keeps claiming it, and the name
    propagates down the design inheritance chain (``config_dict`` -> next plan).

    This helper removes exactly those names -- **only removes**: it never adds
    names, never rewrites code and never replays patches (restoring deleted
    source is nobody's job, per the ``register_component`` contract). The caller
    must run it AFTER the task patch has been applied or rolled back, so
    ``code_root`` is then the authority for what this generation can assemble.

    Mutates ``config`` in place on purpose: ``task_runner`` holds the same dict
    object the loop stores as ``config_dict``, so one in-place heal fixes the
    persisted design file, the node meta and the parent->child chain together.
    Returns the stripped ``[{"name", "reason"}]`` (empty = untouched).

    Every role's design is healed. Role self-designs select against the
    effective (workspace-first) registry, so they accumulate dangling names
    exactly like the task design -- the loop's ``_apply_self_patch`` runs this
    heal at EVERY self-improve exit (successful commit, exhausted/rejected,
    empty patch) and re-saves the design file when anything was stripped (see
    ``loop._heal_self_design``). This is the FORWARD direction; the reverse
    direction -- a name the session dropped for a removal that never landed --
    is ``heal_design_removals`` below.
    """
    if not isinstance(config, dict):
        return []
    # The single component slot is ``tools`` for every role; every role's design
    # is healed (loader resolves each role's own registry; entry_reason's
    # role-directory binding applies as usual)
    slot = "tools"
    if role not in ("task", "planner", "evaluator"):
        return []
    names = config.get(slot)
    if not isinstance(names, (list, tuple)) or not names:
        return []
    from gan.registries.loader import load_registry_for_role
    from gan.tools.assembly import always_on_index, gan_roots
    _tools, rdir, cdir = gan_roots(code_root)
    reg = load_registry_for_role(role, registry_dir=rdir, components_dir=cdir)
    # An always-on tool needs no selection (it is assembled
    # regardless), so "not registered" would read as a lost capability. Name it.
    always_on = set(always_on_index(role, code_root=code_root)) if role != "task" else set()
    kept: List[str] = []
    stripped: List[Dict[str, str]] = []
    for name in names:
        name = str(name)
        if reg.module_path(name) is not None:
            kept.append(name)
        else:
            reason = reg.reason(name) or "not resolvable"
            if reason == "not registered" and f"{name}.py" in always_on:
                reason = ("always-on tool (no selection needed -- it is assembled "
                          "for this role regardless)")
            stripped.append({"name": name, "reason": reason})
    if stripped:
        config[slot] = kept
    return stripped


# Deep ops whose INTENT is "this component should leave the system". A session
# that scheduled one of these AND dropped the name from the component slot has
# said "X is no longer used"; if the removal never landed (the patch was
# exhausted/rejected wholesale, so the committed registry still has X), the
# aligned design is the one that DECLARES X -- anything else is the
# reverse-dangling state (component real, design silent) that no forward heal
# can see and that the audit trail contradicts (records claim a removal).
_REMOVAL_INTENT_OPS = ("unregister_component",)


def heal_design_removals(config: Dict[str, Any], role: str,
                         code_root: Optional[str],
                         records: Optional[List[Dict[str, Any]]] = None,
                         pre_config: Optional[Dict[str, Any]] = None
                         ) -> List[Dict[str, str]]:
    """Put BACK the component selections this session dropped for a removal
    that never landed (the reverse-dangling alignment).

    ``heal_design_slots``/``heal_design_keys`` only strip forward: names the
    committed tree cannot deliver. This one is the mirror image and is the
    reason an exhausted exit cannot simply reuse them -- "component exists but
    the design no longer declares it" is not a dangling *reference*, so no strip
    rule can see it.

    Legality only, never an effect review (so a *deliberate* shallow edit is
    never touched). A name is restored iff ALL four hold:

    1. the session recorded a REMOVAL intent for it (``_REMOVAL_INTENT_OPS``),
    2. the session itself dropped it from the slot -- exact when ``pre_config``
       (the pre-session snapshot) declares the name; without the snapshot, a
       this-session ``deselect_component`` record is the only admissible
       evidence (absence alone is never a licence to add a name back),
    3. the committed registry STILL resolves it (the removal did not land --
       if it did land, the drop is the truth and nothing happens), and
    4. it is not already in the slot.

    Convergence: every condition is stated over the SAME predicate the strip
    direction uses ("does the committed tree resolve this name"), so a pass
    leaves ``slot subset-of resolvable`` and may only re-add a name it already
    resolved -- running this (or the whole heal) twice is a no-op, and no pass
    can manufacture a new dangling reference.

    ``records``/``pre_config`` are read-only inputs; the caller passes the
    session's structured records (never free text) and the design as it was
    BEFORE the session ran. Mutates ``config[slot]`` in place when it restores
    something (appending in pre-session order, so repeated heals are stable).
    Returns ``[{"name", "reason"}]`` (empty = untouched).
    """
    if not isinstance(config, dict) or role not in ("task", "planner", "evaluator"):
        return []
    intent: List[str] = []
    dropped_now: set = set()
    for r in records or []:
        if not isinstance(r, dict):
            continue
        op = str(r.get("op") or "")
        name = r.get("name")
        if not name:
            continue
        if op in _REMOVAL_INTENT_OPS:
            intent.append(str(name))
        elif op == "deselect_component":
            dropped_now.add(str(name))
    if not intent:
        return []
    slot = "tools"
    cur = config.get(slot)
    cur = [str(n) for n in cur] if isinstance(cur, (list, tuple)) else []
    cur_set = set(cur)
    pre_names: Optional[List[str]] = None
    if isinstance(pre_config, dict):
        pv = pre_config.get(slot)
        pre_names = [str(n) for n in pv] if isinstance(pv, (list, tuple)) else []
    from gan.registries.loader import load_registry_for_role
    from gan.tools.assembly import gan_roots
    _tools, rdir, cdir = gan_roots(code_root)
    reg = load_registry_for_role(role, registry_dir=rdir, components_dir=cdir)
    restored: List[Dict[str, str]] = []
    for name in (pre_names if pre_names is not None else sorted(set(intent))):
        if name not in intent or name in cur_set:
            continue  # no removal scheduled, or the design still declares it
        if pre_names is not None:
            if name not in pre_names:
                continue  # not declared before the session -> nothing was dropped
        elif name not in dropped_now:
            continue  # no snapshot and no in-session deselect evidence
        if reg.module_path(name) is None:
            continue  # the removal landed (or it never existed): the drop is truth
        restored.append({"name": name,
                         "reason": ("dropped for a removal that did not land -- the "
                                    "component is still committed, so the selection "
                                    "is restored")})
    if restored:
        config[slot] = cur + [r["name"] for r in restored if r["name"] not in cur_set]
    return restored


def assemble_task_env(
    base_env: Dict[str, str],
    *,
    design_path: str,
    run_dir: str,
    config: Dict[str, Any],
    code_root: Optional[str] = None,
    task_brief: Optional[str] = None,
    response_contract: Optional[str] = None,
) -> Dict[str, str]:
    """Build the environment and sandbox-visible runtime assets for TaskAgent.

    The design, the assembled toolset and the curated knowledge base are copied
    below ``run_dir`` and referenced through their paths inside the task sandbox.
    Benchmark paths are explicitly removed from the inherited environment.
    """
    env = dict(base_env)
    env.pop("GAN_DATASET_ROOT", None)
    env["GAN_SECURE_MODE"] = "1"
    env["PYTHON_DOTENV_DISABLED"] = "1"

    runtime_dir = os.path.join(run_dir, ".gan_runtime")
    os.makedirs(runtime_dir, exist_ok=True)
    shutil.copy2(design_path, os.path.join(runtime_dir, "design.json"))

    # Context-management snapshot (docs/10 §11 D2): the frozen seam core +
    # (non-passthrough modes) the design-selected policy component, copied
    # per generation. The report rides toolset_report.json -> the
    # task_toolset_assembled event; the snapshot is advisory — a failed
    # snapshot degrades to passthrough at the child (fail-open by absence).
    cm_report = materialize_cm_snapshot(run_dir, config, code_root=code_root)
    env["GAN_CM_CORE"] = "/workspace/.gan_runtime/cm"
    # Fixed delivery names (cm_policy.py / cm_assembly.py): the env pins are
    # static, so the broker can pin the SAME values for driver mode — a
    # generation without a delivery leaves the file absent, and the child
    # degrades loudly on the claim-vs-snapshot gap.
    if cm_report.get("policy"):
        env["GAN_CM_POLICY"] = "/workspace/.gan_runtime/cm/cm_policy.py"
    if cm_report.get("assembly"):
        env["GAN_CM_ASSEMBLY"] = "/workspace/.gan_runtime/cm/cm_assembly.py"
    # Task-child CM audit sidecar (docs/10 §11.5): the SANDBOX path only.
    # Nothing is pre-created: the host side lives in the harness OUTPUT tree
    # (``outputs/<run_id>/cm_events.jsonl``), the one tree that is read-write
    # INSIDE the sandbox namespace, and the harness appends it back there
    # after each question. A run-dir sidecar cannot work at all — the run
    # tree is ``--ro-bind`` in there, so a write-back fails with EROFS
    # (CM-02's real cause).
    env["GAN_CM_EVENTS"] = "/workspace/cm_events.jsonl"

    tools_dir = os.path.join(runtime_dir, "tools")
    # Report what the design selected vs what actually got assembled, PER
    # inner generation (the task toolset is re-assembled here, not only at
    # outer startup). The report rides the runtime dir; task_runner surfaces it
    # into node meta + the task_toolset_assembled event. Assembly gaps in the
    # task child are capability degradations to be RECORDED and passed to the
    # planner, not fatal for the generation.
    toolset_report = assemble_tools_dir_reported(
        "task", tools_dir, config=config, include_always_on=False,
        code_root=code_root)

    # Knowledge base: materialize the COMMITTED base whole -- the base
    # is the base; the planner curates it by authoring/removing md files through
    # the deep patch channel, not by toggling a config list. Text-only data,
    # per-file and total caps, skips reported like assembly gaps.
    # Caps are RESERVED cost keys (docs/10 §10): the task runner clamps the
    # design's cost slot IN PLACE pre-persist, so this consumption point reads
    # effective values only; defaults equal the pre-C constants.
    knowledge_report = {"total": 0, "files": [], "skipped": []}
    knowledge_src = os.path.join(str(code_root or ""), "gan", "components", "task",
                                 "knowledge")
    knowledge_dir = os.path.join(runtime_dir, "knowledge")
    from gan.framework import cost_keys as _ck
    task_cost_eff, task_cost_clamps = _ck.effective_all("task", config)
    knowledge_max_file = int(task_cost_eff["knowledge_max_file_chars"])
    knowledge_max_total = int(task_cost_eff["knowledge_max_total_chars"])
    knowledge_report["caps"] = {"knowledge_max_file_chars": knowledge_max_file,
                                "knowledge_max_total_chars": knowledge_max_total}
    if task_cost_clamps:
        knowledge_report["cost_clamped"] = task_cost_clamps
    if os.path.isdir(knowledge_src):
        os.makedirs(knowledge_dir, exist_ok=True)
        total = 0
        for f in sorted(os.listdir(knowledge_src)):
            if not f.endswith(".md") or f.startswith("."):
                continue
            src = os.path.join(knowledge_src, f)
            try:
                text = open(src, "r", encoding="utf-8").read(knowledge_max_file + 1)
            except OSError as e:
                knowledge_report["skipped"].append({"name": f, "reason": f"unreadable: {e}"})
                continue
            if len(text) > knowledge_max_file:
                knowledge_report["skipped"].append({"name": f,
                                                    "reason": "note exceeds per-note cap"})
                continue
            if total + len(text) > knowledge_max_total:
                knowledge_report["skipped"].append({"name": f,
                                                    "reason": "knowledge total cap reached"})
                continue
            with open(os.path.join(knowledge_dir, f), "w", encoding="utf-8") as out:
                out.write(text)
            total += len(text)
            knowledge_report["total"] = total
            knowledge_report["files"].append(f[:-3])

    with open(os.path.join(runtime_dir, "toolset_report.json"), "w",
              encoding="utf-8") as f:
        json.dump({**toolset_report, "knowledge": knowledge_report,
                   "cm": cm_report},
                  f, ensure_ascii=False, indent=2)
    env["GAN_TASK_DESIGN"] = "/workspace/.gan_runtime/design.json"
    env["GAN_TASK_TOOLS_DIR"] = "/workspace/.gan_runtime/tools"
    # The child writes the LOAD outcome of every tool file here (relative to
    # its cwd = run_dir, so it resolves identically with or without a container
    # mount). The assembly report only proves a file was copied; without this the
    # parent could not distinguish "assembled" from "actually loadable".
    env["GAN_TOOLS_LOAD_REPORT"] = ".gan_runtime/tools_load_report.json"
    env["GAN_TASK_KNOWLEDGE_DIR"] = "/workspace/.gan_runtime/knowledge"
    if task_brief:
        env["GAN_TASK_BRIEF"] = task_brief
    if response_contract:
        env["GAN_RESPONSE_CONTRACT"] = response_contract
    return env


# -- run dir ----------------------------------------------------------------
def prepare_run_dir(source_root: str, node_dir: str, patch_str: str, domain: Optional[str] = None) -> Tuple[str, bool]:
    """Return (run_dir, patch_applied).

    Builds a **minimal allowlist copy** of the code (agent runtime + the domain
    package, minus datasets) from ``source_root`` (the per-run code tree), so a
    task run cannot see benchmark labels and is far smaller than a full repo
    copy. With a per-run code tree the patch is already committed there and the
    copy is materialized from it; the copy-side apply is the no-code-tree
    fallback.
    """
    run_dir = os.path.join(node_dir, "repo")
    if os.path.exists(run_dir):
        # Cleanup that records instead of killing the task run: residue the
        # sweep cannot remove (e.g. root-owned eval payloads) is named in the
        # record; the rebuild proceeds and any per-file collision surfaces
        # through the ordinary task-failure accounting (utils/prune policy).
        from utils.prune import safe_rmtree
        safe_rmtree(run_dir, label=f"run dir rebuild cleanup ({run_dir})")
    os.makedirs(run_dir, exist_ok=True)

    for name in _RUNTIME_FILES + _HARNESS_FILES:
        src = os.path.join(source_root, name)
        if os.path.isfile(src):
            dst = os.path.join(run_dir, name)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
    for name in _RUNTIME_DIRS:
        src = os.path.join(source_root, name)
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(run_dir, name), ignore=_PY_IGNORE)
    if domain:
        if domain in _SANDBOXED_BALROG_DOMAINS:
            dom = "balrog"
        else:
            dom = domain.split("_")[0] if "imo_" in domain else domain
        src = os.path.join(source_root, "domains", dom)
        if os.path.isdir(src):
            shutil.copytree(src, os.path.join(run_dir, "domains", dom), ignore=_DOMAIN_IGNORE)
    # NOTE: no gan/ copy (see the allowlist note above): the only
    # framework-dependent component imports its primitive from the base layer,
    # which is present in every run dir.

    applied = bool(apply_patch(run_dir, patch_str)) if (patch_str or "").strip() else False
    return run_dir, applied


# -- dataset / harness / report --------------------------------------------
def prepare_polyglot_questions(
    dataset_root: str,
    run_dir: str,
    domain_cfg: Dict[str, Any],
    num_samples: int,
    sample_seed: Optional[int] = None,
    anchor_ids: Optional[List[str]] = None,
) -> Tuple[str, Dict[str, Any]]:
    """Polyglot (Arch 2): questions.csv straight from the metadata json.

    Each row embeds the exercise's starter files + the writable solution-path
    whitelist (see domains.polyglot.gan_utils). No label column exists: the
    objective outcome is produced by the parent-side eval container.

    Candidate pool + selection (mirrors :func:`select_samples` for CSV
    domains; the draw itself is the shared :func:`select_seeded_positions`):

    - ``eval_task_list`` non-empty: PINNED pool -- candidates are filtered to
      this list first (Arch 2 single-language smoke runs; per-task eval images
      build lazily on first eval).
    - ``eval_task_list`` absent/empty: FULL pool -- every metadata instance
      (all 225, all 6 languages) is a candidate.

    - ``sample_seed is None``: legacy metadata-order prefix slice of the pool
      (deterministic A/B base).
    - ``sample_seed is not None``: anchor rows first (from ``anchor_ids``,
      capped at half the budget), then the remainder drawn without
      replacement -- per-generation rotation, deterministic per
      (base_seed, genid) so resume reproduces the exact draw. Starter files
      are materialized only for the selected rows.

    Returns ``(questions_path, sample_info)``; ``sample_info`` carries the
    audit fields (mode / seed / anchor ids actually present / sampled ids in
    metadata order) for the task_harness_done event.
    """
    from domains.polyglot import gan_utils as pgu
    task_list = domain_cfg.get("eval_task_list") or None
    if sample_seed is not None:
        # Held-out exclusion (docs/15 §12.4-3): the rotating MAIN LINE never
        # draws a val question, in pinned or full-pool mode. The legacy_prefix
        # and "all" branches below are explicit baselines / full evaluations
        # and keep the whole pool (declared exemption, docs/15 §12.5-e).
        heldout = set(_polyglot_heldout_ids(dataset_root))
        pool = [str(i) for i in pgu.load_instance_ids(dataset_root)
                if (not task_list or str(i) in set(task_list))
                and str(i) not in heldout]
        if num_samples is None or num_samples <= 0:
            rows = pgu.load_instances(dataset_root, task_list=task_list,
                                      num_samples=0)
            sample_info = {"mode": "all", "sample_seed": None,
                           "anchor_ids": [],
                           "sampled_ids": [str(r[pgu.QUESTION_ID]) for r in rows]}
        else:
            positions, sample_info = select_seeded_positions(
                pool, int(num_samples), int(sample_seed), anchor_ids)
            selected = sorted({pool[p] for p in positions})
            rows = pgu.load_instances(dataset_root, task_list=selected,
                                      num_samples=0)
    else:
        rows = pgu.load_instances(dataset_root, task_list=task_list,
                                  num_samples=num_samples)
        sample_info = {
            "mode": "legacy_prefix" if num_samples and num_samples > 0 else "all",
            "sample_seed": None,
            "anchor_ids": [],
            "sampled_ids": [str(r[pgu.QUESTION_ID]) for r in rows],
        }
    if not rows:
        raise ValueError("polyglot: no instances selected (check "
                         "eval_task_list / sampling seed / metadata)")
    input_dir = os.path.join(run_dir, "input")
    os.makedirs(input_dir, exist_ok=True)
    questions_path = os.path.join(input_dir, "questions.csv")
    pd.DataFrame(rows).to_csv(questions_path, index=False)
    return questions_path, sample_info


def prepare_polyglot_questions_by_ids(
    dataset_root: str,
    run_dir: str,
    question_ids: List[str],
) -> Tuple[str, Dict[str, Any]]:
    """Pin the polyglot question set to an explicit id list (fixed_ids mode).

    Mirror of :func:`prepare_questions_by_ids` for the metadata domain: the
    fixed-root evaluation must measure every supernode on exactly the same
    questions, so the set is pinned instead of sampled. Requested ids absent
    from the metadata are reported in ``sample_info["missing_ids"]`` rather
    than silently dropped (a silently shorter set would corrupt the comparison
    this exists to enable). Rows keep metadata order. NOTE: the pinned set
    deliberately BYPASSES the main-line held-out exclusion -- these ids ARE
    the evaluation set (docs/15 §12.5-c).
    """
    from domains.polyglot import gan_utils as pgu
    requested = [str(q) for q in (question_ids or [])]
    if not requested:
        raise ValueError("polyglot fixed_ids: empty question id list")
    rows = pgu.load_instances(dataset_root, task_list=sorted(set(requested)),
                              num_samples=0)
    found = {str(r[pgu.QUESTION_ID]) for r in rows}
    missing = [q for q in requested if q not in found]
    if not rows:
        raise ValueError(
            f"polyglot fixed_ids: none of the {len(requested)} requested ids "
            f"resolve in the metadata (first: {missing[:3]})")
    input_dir = os.path.join(run_dir, "input")
    os.makedirs(input_dir, exist_ok=True)
    questions_path = os.path.join(input_dir, "questions.csv")
    pd.DataFrame(rows).to_csv(questions_path, index=False)
    sample_info = {
        "mode": "fixed_ids",
        "sample_seed": None,
        "anchor_ids": [str(r[pgu.QUESTION_ID]) for r in rows],
        "sampled_ids": [str(r[pgu.QUESTION_ID]) for r in rows],
        "requested_ids": requested,
        "missing_ids": missing,
    }
    return questions_path, sample_info


def _normalize_eval_payload_ownership(output_path: str) -> None:
    """Root-phase ownership normalization for polyglot eval payloads.

    The task-broker child runs as root under the driver's private umask, so
    the per-question eval artifacts (``gan_polyglot_<N>/`` docker logs / eval
    markdown / result json) land root-owned 0700/0600 inside the work tree,
    and the unprivileged loop could never clean its own work dir (field audit
    smoke_1030_204345: ``rmtree_failed`` x3 per run -- the root-owned
    DIRECTORY was the deletion blocker; root-owned FILES inside ganop-owned
    dirs were always deletable). The write-side fix in
    ``domains/polyglot/utils.copy_from_container`` covers only the
    chat-history tar path -- THIS host-side write path needs its own pass.

    Advisory: chown the whole eval output tree to the nearest non-root
    ancestor's owner (the run owner by construction); a no-op for
    unprivileged callers; per-target failures are logged by the helper and
    never raised.
    """
    if not (hasattr(os, "geteuid") and os.geteuid() == 0):
        return
    try:
        from pathlib import Path as _Path

        from domains.polyglot.utils import _normalize_extracted_ownership
        _normalize_extracted_ownership(_Path(output_path))
    except Exception as e:  # noqa: BLE001 -- advisory, never break scoring
        print(f"[eval] payload ownership normalization failed ({output_path}): "
              f"{type(e).__name__}: {e}", flush=True)


def run_polyglot_eval(
    predictions_path: str,
    dataset_root: str,
    output_path: str,
) -> Dict[str, Any]:
    """Parent-side polyglot scoring (Arch 2): docker eval of the child patches.

    Each prediction is a unified diff produced by the task child (empty is
    ``no_prediction``); BEFORE dispatch it passes the parent-side pre-flight
    gate (gan.framework.polyglot_patch_repair): the same ``git apply --check``
    the eval-only container runs, plus a repair pass for the corruption classes
    observed in small_1028_0046 (non-solution stanzas, no-trailing-newline
    glue). A patch that still fails the gate is NOT dispatched -- the eval
    records ``no_solution_patch`` and runs NO tests (the container short-
    circuits), while ``solution_patch_apply`` says why.
    Score = resolved/total; the harness's own aggregation json stays next to
    the per-instance artifacts as evidence.
    """
    # Read via the stdlib csv module, NOT pandas: the polyglot predictions
    # can carry binary-poisoned diffs whose content includes NUL bytes, and
    # the pandas C parser silently TRUNCATES a field at the first NUL (field
    # audit small_1028_0046 gen0: python predictions lost ~97% of their bytes
    # here). The gate needs the full bytes to see (and drop) the binary
    # stanza; a truncated field would instead fail the gate as an
    # unexplainable corrupt patch.
    import csv as _csv
    _csv.field_size_limit(min(sys.maxsize, 2 ** 31 - 1))
    rows: List[Tuple[str, str]] = []
    with open(predictions_path, "r", encoding="utf-8", newline="") as f:
        for row in _csv.DictReader(f):
            rows.append((str(row.get("question_id") or ""),
                         row.get("prediction") or ""))
    from gan.framework.polyglot_patch_repair import PatchPreflight
    gate = PatchPreflight(dataset_root)
    patches: Dict[str, str] = {}
    solution_patch_apply: Dict[str, Any] = {}
    try:
        for qid, pred in rows:
            # The gate owns the blank classification too: letting it count
            # no_prediction is what makes solution_patch_summary's denominator
            # explicit (the old caller-side ``continue`` lost the blank count).
            status, dispatch, info = gate.preflight(
                qid, pred if isinstance(pred, str) else "")
            row_info: Dict[str, Any] = {"status": status}
            if info.get("gate_error"):
                row_info["gate_error"] = info["gate_error"]
            if status == "repaired":
                row_info["dropped_files"] = info.get("dropped_files") or []
                row_info["rebuilt_files"] = info.get("rebuilt_files") or []
            solution_patch_apply[qid] = row_info
            if status in ("ok", "repaired"):
                patches[qid] = dispatch
            # rejected/no_prediction: dispatch NOTHING -> the harness records
            # no_solution_patch (short-circuit; no tests) with the reason above.
    finally:
        gate_summary = gate.summary()
        gate.cleanup()
    task_list = [qid for qid, _ in rows]
    from domains.polyglot.harness import harness as polyglot_harness
    run_id = "gan_polyglot"
    polyglot_harness(
        dataset_path=os.path.join(dataset_root, "domains", "polyglot",
                                  "polyglot_benchmark_metadata.json"),
        test_task_list=task_list, num_samples=0,
        model_name_or_path=run_id, model=None, model_patch_paths=None,
        eval_only=True, patches=patches,
        pred_dname=output_path, output_dir=output_path, root_dir=None,
    )
    with open(os.path.join(output_path, f"{run_id}_0.0.json"), "r",
              encoding="utf-8") as f:
        agg = json.load(f)
    total = len(task_list) if task_list else int(agg.get("submitted_instances") or 0)
    resolved = list(agg.get("resolved_ids") or [])
    unresolved = list(agg.get("unresolved_ids") or [])
    no_solution = list(agg.get("no_solution_patch_ids") or [])
    incomplete = list(agg.get("incomplete_ids") or [])
    evaluated = len(resolved) + len(unresolved)
    score = (len(resolved) / total) if total else None
    report = {
        "resolved_rate": score,
        # The deliverable is a unified diff, not an answer string. Name the
        # representation so an offline reader never parses it as prose.
        "prediction_kind": "unified_diff",
        "resolved": resolved,
        "unresolved": unresolved,
        "no_solution_patch": no_solution,
        "incomplete": incomplete,
        # Explicit, unambiguous completion calibers (no bare ``coverage``
        # and no duplicate generic ``total``):
        # questions_total / sample_n_completed / sample_n_evaluated are the
        # three counts; evaluated_coverage = evaluated / questions_total.
        "questions_total": total,
        "sample_n_completed": total,
        "sample_n_evaluated": evaluated,
        "evaluated_coverage": (evaluated / total) if total else None,
        "unevaluated_rate": (1.0 - evaluated / total) if total else None,
        # CSV-domain schema aliases (docs/17 §5.1): the R4 anchor reader
        # (loop._read_per_question) reads question_ids_passed/failed — a miss
        # is a miss, so no_solution_patch/incomplete count as failed. Additive only;
        # the resolved/unresolved views stay the primary evidence.
        "question_ids_passed": list(resolved),
        "question_ids_failed": sorted(
            set(unresolved) | set(no_solution) | set(incomplete)),
        # per-question solution-patch outcome (ok/repaired/rejected/
        # no_prediction): additive-only annotation -- the resolved/unresolved
        # views and the resolved_rate denominator stay EXACTLY as before (a
        # rejected patch is still a miss; the field exists so the miss is
        # attributable).
        "solution_patch_apply": solution_patch_apply,
        "solution_patch_summary": gate_summary,
    }
    report_path = os.path.join(output_path, "report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    # The broker runs under the driver's private umask (_private_driver_umask,
    # 0o077), so root-owned files land at 0o600/0o700 and the outer worker —
    # the run owner, who reads this report for scoring — is refused with
    # EACCES. That surfaced as a misleading "report.json exists but is
    # unparseable" soft-fail plus a task_runner_failed generation. Same
    # compensation the imo_proof grading report already applies.
    os.chmod(report_path, 0o644)
    # Root-phase payload ownership (docs/17 §15): the eval artifacts the
    # harness just wrote (gan_polyglot_<N>/ logs / eval markdown / result
    # json) landed root-owned 0700/0600 inside the work tree, and the
    # unprivileged loop could never clean its own work dir (field audit
    # smoke_1030_204345: rmtree_failed x3 per run). Normalize BEFORE the
    # report returns to the loop -- write-side fix, not cleanup-side masking.
    _normalize_eval_payload_ownership(output_path)
    return report


def uses_parent_scoring(domain: str) -> bool:
    return domain in _PARENT_SCORED_DOMAINS


def domain_runnable_error(domain: str) -> Optional[str]:
    """Why this domain cannot run in the secure driver, or ``None``.

    Only the balrog family needs this today, but the check is phrased as a
    general gate: a domain is RUNNABLE when the framework can give it the full
    contract (sandboxed agent factory + ``domains.yaml`` section + installer).
    Refusing early is the cheap half of P1-8: without it a driver run with
    ``--domains balrog_minihack`` passes domain/sandbox validation and only
    fails later inside the harness -- and, once the package is installed,
    would fall back to an UNTOKENED in-process agent instead of failing.

    Pure (no I/O): the driver and the offline tests share it.
    """
    name = str(domain or "")
    if "balrog" not in name:
        return None
    if name in _SANDBOXED_BALROG_DOMAINS:
        return None
    if name in _UNWIRED_BALROG_DOMAINS:
        return (
            f"domain {name!r} is not wired yet: only "
            f"{sorted(_SANDBOXED_BALROG_DOMAINS)} have a sandboxed per-step "
            f"agent factory, a domains.yaml section (task_brief / "
            f"episode_tasks / per-sample budgets) and an installer path. "
            f"Running it would silently fall back to the IN-PROCESS agent "
            f"factory (no bwrap, no scoped proxy token) -- refusing instead of "
            f"degrading. Wire it first (P1-8), or use one of the two wired "
            f"balrog domains."
        )
    return (
        f"domain {name!r} is not a known balrog domain; the wired set is "
        f"{sorted(_SANDBOXED_BALROG_DOMAINS)} (unwired upstream names: "
        f"{list(_UNWIRED_BALROG_DOMAINS)})"
    )


def derive_sample_seed(base_seed: int, genid: str) -> int:
    """Per-generation seed derived deterministically from the run base seed.

    Pure function of ``(base_seed, genid)``: resume re-derives identical seeds
    without extra state, and different generations never share a draw.
    """
    digest = hashlib.sha256(f"{int(base_seed)}:{str(genid)}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def load_dataset_frame(dataset_root: str, domain: str, subset: str,
                       full_stem: bool = False):
    """Load a domain/subset dataset plus its (id column, ground-truth column).

    Single place that knows the on-disk dataset layout and the domain utils
    column names, so the sampling entries below cannot drift apart (the id
    column used to be re-derived in three separate functions).

    Path resolution is FLEX (2026-10-28 declared-val redesign, docs/15 §12.5):
    ``subset`` may be a legacy splice name (``_filtered_100_val`` ->
    ``dataset{subset}.csv`` / imo ``{name}bench{subset}.csv``) or a DECLARED
    FULL file stem (domains.yaml ``val_subset``, e.g. ``dataset_filtered_100_val``
    / ``gradingbench_filtered_100_val``). Legacy-first precedence keeps every
    existing name resolving exactly as before; the direct
    ``domains/<folder>/<subset>.csv`` candidate is only consulted when the
    spliced path does not exist, so the two conventions cannot collide.
    ``full_stem=True`` skips the legacy candidate entirely.
    """
    utils_prefix = domain.split("_", 1)[1] + "_" if domain.startswith("imo_") else ""
    domain_folder = domain.split("_")[0] if "imo_" in domain else domain
    utils_module = importlib.import_module(f"domains.{domain_folder}.{utils_prefix}utils")
    question_id_col = str(utils_module.QUESTION_ID)
    ground_truth_key = str(utils_module.GROUND_TRUTH_KEY)
    if full_stem:
        rel = f"domains/{domain_folder}/{subset}.csv"
    else:
        if "imo_" in domain:
            rel_legacy = f"domains/imo/{domain.split('_')[-1]}bench{subset}.csv"
        else:
            rel_legacy = f"domains/{domain}/dataset{subset}.csv"
        rel_direct = f"domains/{domain_folder}/{subset}.csv"
        root_abs = os.path.abspath(dataset_root)
        if os.path.isfile(os.path.join(root_abs, rel_legacy)) \
                or not os.path.isfile(os.path.join(root_abs, rel_direct)):
            rel = rel_legacy
        else:
            rel = rel_direct
    dataset = pd.read_csv(os.path.join(os.path.abspath(dataset_root), rel), dtype=str)
    return dataset, question_id_col, ground_truth_key


def load_dataset_ids_declared(dataset_root: str, domain: str, name: str) -> List[str]:
    """Pool of question ids for a DECLARED val-subset file stem (docs/15 §12.5).

    The declared value is the full file stem (``dataset_filtered_100_val`` /
    ``gradingbench_filtered_100_val``), resolved directly under the domain
    folder; a stem that does not exist as a direct file falls back to the
    legacy subset-name splice (``load_dataset_ids``), so an explicit legacy
    ``--set eval.subset=_filtered_100_val`` keeps resolving unchanged.
    """
    name = str(name or "").strip()
    folder = domain.split("_")[0] if "imo_" in domain else domain
    direct = os.path.join(os.path.abspath(dataset_root), "domains", folder,
                          f"{name}.csv")
    if name and os.path.isfile(direct):
        dataset, question_id_col, _gt = load_dataset_frame(
            dataset_root, domain, name, full_stem=True)
        return [str(v) for v in dataset[question_id_col].tolist()]
    return load_dataset_ids(dataset_root, domain, name)


def load_dataset_ids(dataset_root: str, domain: str, subset: str) -> List[str]:
    """Pool of question ids for the domain/subset (parent side only)."""
    dataset, question_id_col, _gt = load_dataset_frame(dataset_root, domain, subset)
    return [str(v) for v in dataset[question_id_col].tolist()]


def load_pool_ids(domain: str, dataset_root: str, subset: str) -> List[str]:
    """Candidate id pool for ANY domain (ids only; no starter/label files).

    THE pool-resolution source, shared by the anchor drawing
    (:func:`ensure_sampling_seed`) and the startup pool-size fail-fast
    (``task_runner.pool_check``): polyglot reads the metadata id list
    (``eval_task_list`` filters the eval side downstream, never this pool),
    balrog domains have no question-pool semantics (episodes), every other
    domain reads its dataset CSV via :func:`load_dataset_ids`.
    """
    if domain == "polyglot":
        from domains.polyglot import gan_utils as _pgu
        pool = [str(i) for i in _pgu.load_instance_ids(dataset_root)]
        # Held-out exclusion (docs/15 §12.4-3 / §12.5-e): the val subset never
        # enters the main-line pool. This source feeds BOTH the main-line
        # anchor drawing (an anchor that is a val question would be answered
        # by the main line every generation, contaminating the evaluation)
        # and the startup pool check (which must report the post-exclusion
        # size honestly). The exclusion covers the WHOLE val file, not only
        # the ids drawn as eval anchors, so changing eval.anchor_k in a later
        # run cannot leak held-out questions into the main line.
        heldout = set(_polyglot_heldout_ids(dataset_root))
        return [i for i in pool if i not in heldout]
    if domain in _SANDBOXED_BALROG_DOMAINS:
        return []
    return load_dataset_ids(dataset_root, domain, subset)


def _polyglot_subset_ids(dataset_root: str, subset_name: str) -> List[str]:
    """Id list of a polyglot subset file (``subsets/<name>.json``).

    The polyglot ``eval.subset`` semantics: the value names a JSON id list
    under ``domains/polyglot/subsets/`` (the small/medium files are the same
    shape, consumed by the DGM-H native CLI). A blank name is the caller's
    "no evaluation set" -> ``[]``; a NAMED-but-missing file also returns
    ``[]`` with a soft note, because the Defect-1 guard will then refuse the
    fixed-root evaluation and the run should say why (docs/15 §12.5-b).
    """
    name = str(subset_name or "").strip()
    if not name:
        return []
    path = os.path.join(dataset_root, "domains", "polyglot", "subsets",
                        f"{name}.json")
    if not os.path.isfile(path):
        _log_soft_sample_note(
            f"polyglot subset file missing: {path}; the fixed-root evaluation "
            f"will be refused by the Defect-1 guard (eval_question_set_missing)")
        return []
    with open(path, "r", encoding="utf-8") as f:
        ids = json.load(f)
    return sorted({str(i) for i in ids})


def _polyglot_heldout_ids(dataset_root: str) -> List[str]:
    """The held-out evaluation ids, for main-line pool exclusion.

    The subset NAME comes from domains.yaml ``val_subset`` (declared per
    domain; full file stem) -- never a literal in framework source (2026-10-28
    declared-val redesign, docs/15 §12.5). Excluded from the MAIN-LINE
    sampling pool so the planner's feedback channel never sees a val question
    (docs/15 §12.4-3). Explicit baseline modes are exempt: ``legacy_prefix``
    and the full (``num_samples<=0``) runs keep the whole pool -- they are
    declared A/B baselines / full evaluations, not the rotating main line.

    STRICT on purpose: the exclusion protects the main line from val
    contamination (R4 anchor criterion + planner feedback), so BOTH a missing
    domains.yaml declaration AND a declared-but-missing/empty file raise
    here -- refusing to start beats silently sampling from the full pool.
    (The EVAL-side reader ``_polyglot_subset_ids`` keeps its soft semantics:
    there the Defect-1 guard refuses val_mean instead.)
    """
    from gan.framework.loader import load_registry, resolve_domain
    declared = str((resolve_domain(load_registry(), "polyglot") or {})
                   .get("val_subset") or "").strip()
    if not declared:
        raise ValueError(
            "domains.yaml polyglot val_subset declaration is missing/empty: "
            "the held-out exclusion cannot be resolved, and running without "
            "it would leak val questions into the main-line pool (R4 anchor "
            "contamination). Declare val_subset for polyglot or remove the "
            "domain.")
    ids = _polyglot_subset_ids(dataset_root, declared)
    if not ids:
        raise ValueError(
            f"polyglot val subset (domains.yaml val_subset={declared!r}) "
            f"resolved to zero ids: refusing to run with an empty held-out "
            f"exclusion (val leakage risk). Restore the subset file.")
    return ids


def select_seeded_positions(
    ids: List[str],
    num_samples: int,
    sample_seed: int,
    anchor_ids: Optional[List[str]] = None,
    challenge_ids: Optional[List[str]] = None,
) -> Tuple[List[int], Dict[str, Any]]:
    """Position-level seeded draw -- the ONE sampling policy for every domain.

    Base anchor rows come first (capped at HALF the budget), followed by every
    distinct challenge row. The remainder is drawn WITHOUT replacement from
    the rest of the pool with ``random.Random(sample_seed)``. Challenge rows
    are never silently truncated; callers must reduce the challenge set or
    increase ``num_samples`` when the requested set does not fit.
    """
    anchor_req = [str(a) for a in (anchor_ids or [])]
    challenge_req = [str(q) for q in (challenge_ids or [])]
    missing_challenges = [q for q in challenge_req if q not in set(ids)]
    if missing_challenges:
        raise ValueError(f"challenge qid(s) missing from train subset: {missing_challenges}")
    anchor_set: Dict[str, int] = {}
    for pos, qid in enumerate(ids):
        if qid in anchor_req and qid not in anchor_set:
            anchor_set[qid] = pos
    anchor_positions = sorted(anchor_set.values())
    # Anchor core must never consume the whole budget: cap at half.
    anchor_positions = anchor_positions[: max(0, num_samples // 2)]
    anchor_position_set = set(anchor_positions)
    challenge_positions = sorted({
        pos for pos, qid in enumerate(ids)
        if qid in set(challenge_req) and pos not in anchor_position_set
    })
    if len(anchor_positions) + len(challenge_positions) > num_samples:
        raise ValueError(
            "base anchors plus challenge anchors exceed num_samples: "
            f"{len(anchor_positions)} + {len(challenge_positions)} > {num_samples}")
    selected_anchor_positions = anchor_position_set | set(challenge_positions)
    pool_positions = [p for p in range(len(ids)) if p not in selected_anchor_positions]
    n_rest = min(num_samples - len(selected_anchor_positions), len(pool_positions))
    rng = random.Random(int(sample_seed))
    drawn = sorted(rng.sample(pool_positions, n_rest)) if n_rest > 0 else []
    positions = sorted(anchor_positions + challenge_positions + drawn)
    challenge_set = set(challenge_req)
    return positions, {
        "mode": "seeded",
        "sample_seed": int(sample_seed),
        "anchor_ids": [ids[p] for p in anchor_positions],
        "challenge_ids": [ids[p] for p in positions if ids[p] in challenge_set],
        "sampled_ids": [str(ids[p]) for p in positions],
    }


def select_samples(
    dataset: pd.DataFrame,
    question_id_col: str,
    num_samples: int,
    sample_seed: Optional[int] = None,
    anchor_ids: Optional[List[str]] = None,
    challenge_ids: Optional[List[str]] = None,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Question selection with two modes (replaces the fixed prefix slice).

    - ``sample_seed is None``: legacy behaviour -- the first ``num_samples``
      rows of the file (deterministic prefix; kept as the explicit A/B base).
    - ``sample_seed is not None``: base anchor rows first (``anchor_ids``),
      then required ``challenge_ids``, then the remainder drawn without
      replacement from the rest of the pool with ``random.Random(sample_seed)``.
      Selection is deterministic for a given (seed, pool) and recorded via the
      returned info dict. ``num_samples <= 0`` returns the full dataset.

    Returns ``(selected_dataset, info)`` where info carries the audit fields
    (mode / seed / base anchor ids / challenge ids / sampled ids in file order).
    """
    challenge_req = [str(q) for q in (challenge_ids or [])]
    if num_samples is None or num_samples <= 0:
        ids = [str(v) for v in dataset[question_id_col].tolist()]
        missing = [q for q in challenge_req if q not in set(ids)]
        if missing:
            raise ValueError(f"challenge qid(s) missing from train subset: {missing}")
        challenge_set = set(challenge_req)
        return dataset, {"mode": "all", "sample_seed": None,
                         "anchor_ids": [],
                         "challenge_ids": [q for q in ids if q in challenge_set],
                         "sampled_ids": (ids if challenge_req else [])}
    if sample_seed is None:
        ids = [str(v) for v in dataset[question_id_col].tolist()]
        id_set = set(ids)
        missing = [q for q in challenge_req if q not in id_set]
        if missing:
            raise ValueError(f"challenge qid(s) missing from train subset: {missing}")
        selected_positions = list(range(min(int(num_samples), len(ids))))
        selected_set = set(selected_positions)
        challenge_positions = [pos for pos, qid in enumerate(ids)
                               if qid in set(challenge_req)
                               and pos not in selected_set]
        if len(selected_positions) + len(challenge_positions) > int(num_samples):
            raise ValueError(
                "legacy prefix plus challenge anchors exceed num_samples: "
                f"{len(selected_positions)} + {len(challenge_positions)} > {num_samples}")
        remaining = [pos for pos in range(len(ids))
                     if pos not in selected_set and pos not in set(challenge_positions)]
        take = int(num_samples) - len(selected_positions) - len(challenge_positions)
        selected_positions = sorted(selected_positions + challenge_positions + remaining[:take])
        selected = dataset.iloc[selected_positions]
        selected_ids = [ids[pos] for pos in selected_positions]
        return selected, {"mode": "legacy_prefix", "sample_seed": None,
                          "anchor_ids": [],
                          "challenge_ids": [q for q in selected_ids if q in set(challenge_req)],
                          "sampled_ids": selected_ids}
    ids = [str(v) for v in dataset[question_id_col].tolist()]
    positions, info = select_seeded_positions(
        ids, int(num_samples), int(sample_seed), anchor_ids, challenge_ids)
    selected = dataset.iloc[positions]
    return selected, info


def proportional_allocate(counts: Dict[str, int], k: int) -> Dict[str, int]:
    """Largest-remainder allocation of ``k`` draws across categories.

    Floors first, then leftover seats go to the largest fractional remainders
    (``(k*n) % total``), ties broken by category name -- fully deterministic.
    For ``k <= total`` every category keeps ``alloc[c] <= counts[c]`` and the
    allocation sums to exactly ``k``; ``k`` above the pool size clamps to it.
    """
    total = sum(counts.values())
    k = max(0, min(int(k), total))
    if not counts or k == 0:
        return {}
    alloc = {c: (k * n) // total for c, n in counts.items()}
    order = sorted(counts, key=lambda c: (-(k * counts[c] % total), c))
    for c in order[: k - sum(alloc.values())]:
        alloc[c] += 1
    return alloc


def _pool_categories(domain: str, dataset_root: str,
                     pool: List[str]) -> Dict[str, str]:
    """Category (today: polyglot language) per pool id, ``{}`` = none.

    Only polyglot declares a category column; every other domain keeps the
    uniform id draw (behaviour unchanged). The eval-subset ids resolve through
    the same metadata, so one resolver serves both anchor cores.
    """
    if domain != "polyglot":
        return {}
    from domains.polyglot import gan_utils as _pgu
    lang = _pgu.load_language_map(dataset_root)
    return {i: lang.get(i, "") for i in pool}


def _stratified_sample(
    pool: List[str],
    categories: Dict[str, str],
    k: int,
    rng: random.Random,
) -> Tuple[List[str], Dict[str, int]]:
    """Proportional per-category draw (largest remainder); uniform fallback.

    ``categories == {}`` (domains with no category column) keeps the exact
    historical behaviour: one uniform ``rng.sample`` over the whole pool.
    Otherwise each category receives its proportional share of ``k`` and is
    sampled within-category from the SAME ``rng`` -- deterministic per seed;
    categories iterate in sorted order, ids in pool order. Returns the drawn
    ids (sorted, matching the historical seed-file ordering convention) and
    the realized per-category allocation for audit (``{}`` on the fallback).
    """
    k = max(0, min(int(k), len(pool)))
    if k == 0:
        return [], {}
    if not categories:
        return sorted(rng.sample(pool, k)), {}
    by_cat: Dict[str, List[str]] = {}
    for i in pool:  # within-category order = pool order (deterministic)
        by_cat.setdefault(categories.get(i, ""), []).append(i)
    alloc = proportional_allocate({c: len(v) for c, v in by_cat.items()}, k)
    picked: List[str] = []
    for cat in sorted(by_cat):
        n = int(alloc.get(cat, 0))
        if n:
            picked.extend(rng.sample(by_cat[cat], n))
    return sorted(picked), alloc


def episode_anchor_budget(domain_cfg: Dict[str, Any], num_samples: int) -> int:
    """Anchors PER TASK for an episode domain (``0`` = no episode plan).

    ``domains.yaml anchor_episodes_per_task``: ``auto`` (the default) is
    ``min(n, max(1, n // 2))`` -- the paper_review rule (half the budget stays
    paired) with a FLOOR of one, because ``num_samples=1`` would otherwise give
    ``1 // 2 == 0`` and silently disable the anchor core (and with it the LCB
    parent selector). An explicit integer is clamped to ``[0, n]``.
    """
    tasks = domain_cfg.get("episode_tasks") or []
    n = int(num_samples or 0)
    if not tasks or n <= 0:
        return 0
    declared = domain_cfg.get("anchor_episodes_per_task", "auto")
    if declared is None or str(declared).strip().lower() in ("", "auto"):
        return min(n, max(1, n // 2))
    return max(0, min(int(declared), n))


def episode_eval_budget(domain_cfg: Dict[str, Any],
                        override: Optional[int] = None) -> int:
    """EVALUATION episodes PER TASK for an episode domain (``0`` = disabled).

    The episode domain's analogue of ``eval.anchor_k``: the fixed-root
    evaluation must run an episode set that no sampling rule can move, so the
    run freezes ``eval_episodes_per_task`` episodes per task and every
    evaluation round replays exactly those.

    ``loop.yaml eval.episodes_per_task`` (``override``) is THREE-STATE, mirroring
    ``eval.subset``: ``None`` = inherit the domain's declaration
    (``domains.yaml eval_episodes_per_task``), ``0`` = explicitly OFF, ``>0`` =
    an explicit per-task count.

    Deliberately NOT capped by ``num_samples`` (unlike a question set): the
    harness is told ``eval.num_episodes.<env> = N`` for the evaluation launch and
    the frozen list carries exactly ``N`` ids per task, so there is no re-slice
    that could silently truncate it. A count larger than the main line's simply
    buys a tighter evaluation at proportionally higher cost.
    """
    tasks = domain_cfg.get("episode_tasks") or []
    if not tasks:
        return 0
    if override is not None:
        return max(0, int(override))
    declared = domain_cfg.get("eval_episodes_per_task")
    if declared is None or str(declared).strip() in ("", "auto"):
        return 0
    return max(0, int(declared))


def episode_eval_launch(seed_info: Dict[str, Any],
                        domain_cfg: Optional[Dict[str, Any]] = None
                        ) -> Optional[Dict[str, Any]]:
    """The fixed-root evaluation's EPISODE plan from the run seed file, or None.

    A question-domain run has no ``eval_episode_ids``, so this returns ``None``
    and the caller keeps the questions.csv path untouched. An episode run with a
    frozen evaluation plan returns the ids plus the PER-TASK count, which is what
    the harness needs (``eval.num_episodes.<env>``), NOT the id count: a balrog
    launch runs every declared task, ``N`` episodes each.

    Malformed ids RAISE (``ValueError`` from ``split_episode_id``) instead of
    being skipped -- silently shrinking the evaluation set would corrupt exactly
    the comparison it exists to enable.
    """
    ids = [str(x) for x in ((seed_info or {}).get("eval_episode_ids") or [])]
    if not ids:
        return None
    per_task = int((seed_info or {}).get("eval_episodes_per_task") or 0)
    if per_task <= 0:
        raise ValueError(
            "episode evaluation plan has ids but no eval_episodes_per_task; "
            "the harness launch count cannot be derived")
    tasks = [str(t) for t in ((domain_cfg or {}).get("episode_tasks") or [])]
    for raw in ids:
        split_episode_id(raw)  # refuses a malformed id instead of dropping it
    if tasks and len(ids) != len(tasks) * per_task:
        raise ValueError(
            f"episode evaluation plan is inconsistent: {len(ids)} ids for "
            f"{len(tasks)} tasks x {per_task} episodes")
    return {"episode_ids": ids, "per_task": per_task, "tasks": tasks}


def final_episode_launch(seed_info: Dict[str, Any],
                         domain_cfg: Optional[Dict[str, Any]] = None
                         ) -> Optional[Dict[str, Any]]:
    """The independent final-test episode plan, separate from evolution eval."""
    ids = [str(x) for x in ((seed_info or {}).get("final_episode_ids") or [])]
    if not ids:
        return None
    if len(set(ids)) != len(ids):
        raise ValueError("final-test episode plan contains duplicate IDs")
    per_task = int((seed_info or {}).get("final_episodes_per_task") or 0)
    if per_task <= 0:
        raise ValueError(
            "final-test episode plan has ids but no final_episodes_per_task")
    tasks = [str(t) for t in ((domain_cfg or {}).get("episode_tasks") or [])]
    for raw in ids:
        split_episode_id(raw)
    if tasks and len(ids) != len(tasks) * per_task:
        raise ValueError(
            f"final-test episode plan is inconsistent: {len(ids)} ids for "
            f"{len(tasks)} tasks x {per_task}")
    if tasks:
        planned_tasks = [split_episode_id(raw)[0] for raw in ids]
        if set(planned_tasks) != set(tasks):
            raise ValueError("final-test episode plan tasks do not match the domain")
        if any(planned_tasks.count(task) != per_task for task in tasks):
            raise ValueError("final-test episode plan has uneven per-task counts")
    return {"episode_ids": ids, "per_task": per_task, "tasks": tasks}


def challenge_val_launch(seed_info: Dict[str, Any],
                         domain_cfg: Optional[Dict[str, Any]],
                         scope_id: Any) -> Optional[Dict[str, Any]]:
    """The CHALLENGE-VAL round's episode plan for one outer (docs/21 §4.1), or None.

    A challenge-val round is a fixed-root evaluation of its own scope
    (``cval_outer<N>``): it plays the ``instances.eval`` sibling of every
    challenge this outer's generations answered, and NOTHING else. It is
    deliberately a SEPARATE round rather than extra slots in the frozen core
    eval, for two reasons:

    * the frozen core (``eval_episode_ids``) must stay byte-identical so
      ``val_mean`` remains comparable across outers -- a challenge would
      otherwise change the exam of the very number that selects parents;
    * the sibling must be played by the SAME code (the supernode) but must not
      disturb the core's per-task episode count.

    Every declared task still runs, because the harness runs all of them: tasks
    without a challenge get their FIRST frozen core episode as the single anchor,
    so the plan is fully deterministic (no rotating draw, ``sample_seed`` stays
    None) and the extra episodes are ordinary core measurements the loop simply
    does not read as ``challenge_val``.

    Returns ``None`` when this scope has no challenge episodes (the round is then
    not launched at all).
    """
    table = ((seed_info or {}).get("challenge_val_episodes") or {})
    row = table.get(str(scope_id)) if isinstance(table, dict) else None
    if not isinstance(row, dict):
        return None
    ids = [str(x) for x in (row.get("episode_ids") or []) if str(x)]
    if not ids:
        return None
    per_task = int(row.get("per_task") or 0)
    if per_task <= 0:
        raise ValueError(
            f"challenge-val plan {scope_id!r} has ids but no positive per_task")
    for raw in ids:
        split_episode_id(raw)  # a malformed id is refused, never dropped
    return {
        "mode": "challenge_val",
        "num_samples": per_task,
        "anchor_ids": ids,
        "sample_seed": None,
        "questions_required": False,
        "subset": str(row.get("subset") or ""),
        "episode_ids": ids,
        "per_task": per_task,
    }


def fixed_eval_launch_plan(seed_info: Dict[str, Any],
                           domain_cfg: Optional[Dict[str, Any]],
                           *, default_subset: str,
                           scope_id: Any = None
                           ) -> Dict[str, Any]:
    """What a FIXED-ROOT EVALUATION launch feeds the harness (ONE decision point).

    Mutually exclusive shapes, derived from the run seed file:

    ``final_test`` (independent post-evolution episode test)
        ``final_outer<N>_s<M>`` requires its own ``final_episode_ids``. Missing
        final IDs fail closed; evolution evaluation IDs are never a fallback.

    ``challenge_val`` (episode domains, one extra round per outer)
        The challenges' ``instances.eval`` siblings for THIS outer. Selected by
        ``scope_id`` (``cval_outer<N>``) and checked FIRST: a challenge-val scope
        must never fall into the frozen core plan, and the core scope must never
        pick up a challenge episode.

    ``episodes`` (episode domains, balrog)
        ``eval_episode_ids`` -- a frozen ``<task>#<seed>`` list -- becomes the
        harness ANCHOR list (``plan_episodes`` fills every slot from it, so the
        round has no rotating half and ``sample_seed`` stays ``None``), and the
        harness launch count is the PER-TASK count, not ``len(ids)`` (which is
        tasks x N). No ``questions.csv`` exists for this shape.
    ``questions`` (CSV / polyglot / imo domains)
        ``eval_anchor_ids`` -- the pinned question ids -- was already materialized
        into ``input/questions.csv`` by the eval runner, so the launch count is
        exactly ``len(ids)`` and the file is REQUIRED.

    Returned keys: ``mode``, ``num_samples``, ``anchor_ids``, ``sample_seed``,
    ``questions_required``, ``subset``, ``episode_ids``, ``per_task``.
    """
    if scope_id is not None:
        cval = challenge_val_launch(seed_info, domain_cfg, scope_id)
        if cval:
            if not cval["subset"]:
                cval["subset"] = str(default_subset)
            return cval
        if str(scope_id).startswith("cval_"):
            # FAIL CLOSED: a challenge-val scope with no registered plan must not
            # fall through to the FROZEN CORE plan -- that would play the core
            # exam and report it as a challenge generalization result, i.e. a
            # wrong answer to a different question.
            raise ValueError(
                f"challenge-val scope {scope_id!r} has no challenge_val_episodes "
                f"entry in the run seed file; refusing to fall back to the core "
                f"evaluation plan")
        if str(scope_id).startswith("final_outer"):
            final_plan = final_episode_launch(seed_info, domain_cfg)
            if not final_plan:
                raise ValueError(
                    f"final-test scope {scope_id!r} has no final_episode_ids; "
                    "refusing to fall back to the evolution evaluation set")
            return {
                "mode": "final_test",
                "num_samples": int(final_plan["per_task"]),
                "anchor_ids": list(final_plan["episode_ids"]),
                "sample_seed": None,
                "questions_required": False,
                "subset": str(default_subset),
                "episode_ids": list(final_plan["episode_ids"]),
                "per_task": int(final_plan["per_task"]),
            }
    episode = episode_eval_launch(seed_info, domain_cfg)
    if episode:
        return {
            "mode": "episodes",
            "num_samples": int(episode["per_task"]),
            "anchor_ids": list(episode["episode_ids"]),
            "sample_seed": None,
            "questions_required": False,
            "subset": str(default_subset),
            "episode_ids": list(episode["episode_ids"]),
            "per_task": int(episode["per_task"]),
        }
    ids = [str(x) for x in ((seed_info or {}).get("eval_anchor_ids") or [])]
    if not ids:
        raise ValueError(
            "fixed-root eval has no eval_anchor_ids (question set) and no "
            "eval_episode_ids (episode plan); nothing can be pinned")
    return {
        "mode": "questions",
        "num_samples": len(ids),
        "anchor_ids": [],
        "sample_seed": None,
        "questions_required": True,
        "subset": str((seed_info or {}).get("eval_subset") or default_subset),
        "episode_ids": [],
        "per_task": 0,
    }


def ensure_sampling_seed(
    output_dir: str,
    domain: str,
    subset: str,
    dataset_root: str,
    num_samples: int,
    anchor_k: int = 2,
    base_seed: Optional[int] = None,
    eval_subset: Optional[str] = None,
    eval_anchor_k: int = 0,
    eval_episodes_per_task: int = 0,
) -> Dict[str, Any]:
    """Create (or reload) the run-persistent sampling seed + anchor core.

    Idempotent: the seed file lives at ``<output_dir>/ckpt/sample_seed.json``
    and survives resume -- a re-run with the same output_dir reuses the exact
    base seed and anchor ids (comparability with already-scored generations).

    ``eval_subset`` / ``eval_anchor_k`` add the run-persistent EVALUATION
    anchor core (``eval_anchor_ids``), a second, independent fixed question set
    used only by the fixed-root evaluation. Because the loader is
    skip-if-exists, both fields only materialize for a NEW run dir -- an old
    dir keeps its historical sampling and its historical (no-val) supernodes.

    ``eval_episodes_per_task`` is the EPISODE domain's version of the same idea
    (there is no question dataset to hold out): it freezes
    ``eval_episode_ids`` from ``episode_tasks`` with ``EVAL_KIND``, used by every
    fixed-root evaluation round of the run.

    BOTH cores draw PROPORTIONALLY across polyglot languages (largest
    remainder, ``proportional_allocate`` / ``_stratified_sample``): the frozen
    anchor composition then matches the pool's language mix by construction
    instead of by small-sample luck. The realized per-category allocation is
    recorded as ``anchor_alloc`` / ``eval_anchor_alloc`` in the seed file and
    the ``sampling_seed_ready`` event. Domains without a category column
    (CSV) keep the uniform draw; the seed recipe strings are unchanged, so
    resume determinism is preserved (realized anchor SETS differ from the
    pre-proportional policy only across NEW run dirs).
    """
    seed_path = os.path.join(output_dir, "ckpt", "sample_seed.json")
    if os.path.isfile(seed_path):
        with open(seed_path, "r", encoding="utf-8") as f:
            return json.load(f)
    if base_seed is None:
        base_seed = int.from_bytes(os.urandom(8), "big")
    anchor_ids: List[str] = []
    anchor_alloc: Dict[str, int] = {}
    domain_cfg: Dict[str, Any] = {}
    try:
        from gan.framework.loader import load_registry, resolve_domain
        domain_cfg = resolve_domain(load_registry(), domain) or {}
    except Exception as exc:  # noqa: BLE001 -- registry trouble must not kill sampling
        _log_soft_sample_note(f"domain registry unavailable ({exc}); no episode plan")
    episode_tasks = [str(t) for t in (domain_cfg.get("episode_tasks") or [])]
    episode_anchor_per_task = 0
    if episode_tasks:
        # EPISODE domain (balrog): one "question" is one EPISODE, identified by
        # ``<task>#<seed>`` (utils/episode_seed, measured reproducible through
        # env.reset(seed=...)). The anchor core is therefore a frozen list of
        # (task, seed) pairs -- the paired half of the main line, and the
        # evidence the LCB parent selector reads back through report.json.
        # ``sampling.anchor_k`` (a QUESTION count, default 10) deliberately does
        # NOT apply here: it would stack 10 fixed episodes onto every task.
        episode_anchor_per_task = episode_anchor_budget(domain_cfg, num_samples)
        for task in episode_tasks:
            for i in range(episode_anchor_per_task):
                seed = derive_episode_seed(int(base_seed), ANCHOR_KIND, task, i)
                anchor_ids.append(episode_id(task, seed))
            anchor_alloc[task] = episode_anchor_per_task
        if episode_anchor_per_task <= 0:
            _log_soft_sample_note(
                "episode domain with num_samples<=0: no anchor episodes drawn "
                "(the run keeps its historical random seeds)")
    try:
        # Episode domains never consult a "question pool": their anchor core was
        # already built above from ``episode_tasks`` (one seed per task slot).
        # polyglot: anchors come from the FULL metadata pool (a pinned
        # eval_task_list filters only the eval side, so anchors simply find
        # no row when a pinned pool excludes them); CSV domains read their
        # dataset. One resolver for all of them.
        # Draw is PROPORTIONAL across polyglot languages (largest remainder):
        # the anchor core is frozen for the whole run, so a small uniform id
        # draw bakes its language skew into every generation (k=9 uniform
        # anchors left cpp unanchored in ~32% of simulated runs). CSV domains
        # have no category column and keep the uniform draw.
        pool = [] if episode_tasks else load_pool_ids(domain, dataset_root, subset)
        k = max(0, min(int(anchor_k), int(num_samples) // 2 if num_samples > 0 else 0))
        if pool and k > 0:
            rng = random.Random(f"{int(base_seed)}:anchor")
            anchor_ids, anchor_alloc = _stratified_sample(
                pool, _pool_categories(domain, dataset_root, pool), k, rng)
    except Exception as exc:  # noqa: BLE001 -- anchor drawing must never kill a run
        anchor_ids = []
        anchor_alloc = {}
        _log_soft_sample_note(f"anchor drawing failed ({exc}); continuing without anchors")
    # Evaluation anchor core (docs/14 section 5.5): the fixed-root evaluation
    # runs on its OWN question set, drawn ONCE per run and identical in every
    # outer, so a supernode is measured on the same questions as its siblings.
    # It is deliberately independent of the main chain's ``anchor_k`` and NOT
    # subject to the ``num_samples // 2`` cap above -- that cap protects the
    # main line's PAIRING (half anchor, half fresh draw), whereas an evaluation
    # set wants to be entirely fixed. Measured: a k=2 evaluation core has zero
    # discriminating power (one always-right plus one always-wrong question; the
    # constant-policy arm A1 scored exactly 0.5000 over 36 generations).
    eval_ids: List[str] = []
    eval_alloc: Dict[str, int] = {}
    eval_subset_used = str(eval_subset or "")
    eval_k_used = max(0, int(eval_anchor_k or 0))
    # EPISODE domains (balrog): the evaluation set is a frozen list of
    # (task, episode seed) pairs drawn with EVAL_KIND, so it can never collide
    # with the main-line anchor core or with a generation's rotating half. It is
    # independent of ``eval.subset`` (there is no question dataset to hold out):
    # ``domains.yaml eval_episodes_per_task`` declares it, ``loop.yaml
    # eval.episodes_per_task`` overrides it. Wired into the fixed-root evaluation
    # by ``fixed_eval_launch_plan`` (broker) + ``DomainTaskRunner.fixed_episode_ids``.
    #
    # Kept in its OWN list: ``eval_anchor_ids`` means "pinned QUESTION ids" and a
    # non-empty value there would let the question-shaped eval runner claim an
    # episode plan (``prepare_questions_by_ids`` against a dataset that has no
    # such ids). The two shapes stay distinguishable in the seed file.
    episode_eval_ids: List[str] = []
    episode_eval_per_task = 0
    if episode_tasks and int(eval_episodes_per_task or 0) > 0:
        episode_eval_per_task = int(eval_episodes_per_task)
        for task in episode_tasks:
            for i in range(episode_eval_per_task):
                seed = derive_episode_seed(int(base_seed), EVAL_KIND, task, i)
                episode_eval_ids.append(episode_id(task, seed))
            eval_alloc[task] = episode_eval_per_task
    if not episode_eval_ids and eval_subset_used and eval_k_used > 0:
        try:
            if domain == "polyglot":
                # eval.subset names a polyglot subset file (subsets/<name>.json
                # id list; small/medium precedent) -- the held-out evaluation
                # candidate pool (docs/15 §12.5-b). Missing/blank -> [] and the
                # Defect-1 guard then refuses val_mean instead of publishing an
                # incomparable number.
                eval_pool = _polyglot_subset_ids(dataset_root, eval_subset_used)
            elif domain in _SANDBOXED_BALROG_DOMAINS:
                eval_pool = []
            else:
                # Declared full file stem first (domains.yaml val_subset
                # convention), legacy subset-name splice as the fallback.
                eval_pool = load_dataset_ids_declared(
                    dataset_root, domain, eval_subset_used)
            if eval_pool:
                # Same proportional policy as the main-line core: the eval set
                # is equally frozen per run, and val.json is itself a
                # proportional-by-language allocation (docs/15 §12.6) -- a
                # uniform sub-draw of it would re-introduce the skew the
                # subset was built to avoid. k clamps to the pool inside
                # _stratified_sample (k=18 over the 18-id val -> the whole set).
                erng = random.Random(f"{int(base_seed)}:eval_anchor")
                eval_ids, eval_alloc = _stratified_sample(
                    eval_pool, _pool_categories(domain, dataset_root, eval_pool),
                    eval_k_used, erng)
        except Exception as exc:  # noqa: BLE001 -- evaluation may fall back
            eval_ids = []
            eval_alloc = {}
            _log_soft_sample_note(
                f"eval anchor drawing failed ({exc}); the fixed-root evaluation "
                f"will fall back to a seeded draw over the main subset")
    info = {"base_seed": int(base_seed), "anchor_ids": anchor_ids,
            "anchor_alloc": anchor_alloc,
            "domain": domain, "subset": subset,
            "eval_anchor_ids": eval_ids,
            "eval_anchor_alloc": eval_alloc,
            "eval_subset": eval_subset_used,
            "eval_anchor_k": eval_k_used,
            # Episode plan (balrog; empty for question domains). The seed file is
            # the ONE place a run's episode identity is frozen: anchors here,
            # rotating seeds re-derived per generation from base_seed+genid, the
            # evaluation set (EVAL_KIND) used by every fixed-root evaluation, and
            # the recipe string so a future rule change is detectable.
            "eval_episode_ids": episode_eval_ids,
            "eval_episodes_per_task": episode_eval_per_task,
            "episode_tasks": episode_tasks,
            "anchor_episodes_per_task": episode_anchor_per_task,
            "episode_rule": EPISODE_RULE if episode_tasks else ""}
    os.makedirs(os.path.dirname(seed_path), exist_ok=True)
    tmp = seed_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f, indent=2)
    os.replace(tmp, seed_path)
    return info


def challenge_episodes_path(output_dir: str) -> str:
    return os.path.join(output_dir, "ckpt", "sample_seed.json")


def register_challenge_episodes(output_dir: str, genid: Any,
                                episode_ids: Iterable[str]) -> List[str]:
    """Freeze the CHALLENGE episodes of ONE generation into the run seed file.

    WHY THE SEED FILE (and not a new transport): the sampling plan of a
    generation is deliberately derived ROOT-SIDE from ``ckpt/sample_seed.json``
    (``task_broker``) so no worker can choose which episodes it is graded on. A
    challenge train instance therefore has to be registered HERE, before the task
    run, and the broker appends it to the anchor list it already computes. The
    transport stays unchanged and the audit trail is the same file that already
    answers "which episodes did this run use".

    Idempotent per genid: a resumed generation re-registers the same list (the
    ledger's consumption is idempotent too), and a DIFFERENT list for the same
    genid is REFUSED -- a generation cannot swap its exam mid-flight.
    """
    ids = [str(i) for i in (episode_ids or ()) if str(i)]
    path = challenge_episodes_path(output_dir)
    try:
        with open(path, "r", encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"challenge episodes need the run seed file at {path} "
            f"(challenge authoring requires seeded episode sampling): {exc}") from exc
    if not isinstance(info, dict):
        raise RuntimeError(f"run seed file at {path} is not an object")
    table = info.get("challenge_episodes")
    if not isinstance(table, dict):
        table = {}
    key = str(genid)
    existing = table.get(key)
    if existing is not None:
        if [str(x) for x in existing] != ids:
            raise RuntimeError(
                f"challenge episodes for generation {key} are already "
                f"{existing} and cannot be changed to {ids}")
        return ids
    if not ids:
        return []
    table[key] = ids
    info["challenge_episodes"] = table
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f, indent=2)
    os.replace(tmp, path)
    return ids


def register_challenge_val_episodes(output_dir: str, scope_id: Any,
                                    episode_ids: Iterable[str], *,
                                    per_task: int = 1,
                                    fallback_ids: Iterable[str] = (),
                                    ) -> List[str]:
    """Freeze ONE challenge-val round's episodes into the run seed file.

    Same discipline as :func:`register_challenge_episodes` (root-side sampling,
    idempotent per scope, a different list for the same scope is refused). The
    ``fallback_ids`` are the frozen core eval episodes of the tasks that have no
    challenge: they fill those tasks' single slot so the round stays fully
    deterministic instead of drawing a rotating episode per task.
    """
    ids = [str(i) for i in (episode_ids or ()) if str(i)]
    if not ids:
        return []
    path = challenge_episodes_path(output_dir)
    try:
        with open(path, "r", encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"challenge-val episodes need the run seed file at {path}: {exc}") from exc
    if not isinstance(info, dict):
        raise RuntimeError(f"run seed file at {path} is not an object")
    per_task = int(per_task or 0)
    if per_task <= 0:
        raise RuntimeError("challenge_val per_task must be positive")
    # The harness runs the same number of episodes for every task. Fill every
    # unused slot so the actual plan never contains unpinned random episodes.
    fallback_by_task: Dict[str, List[str]] = {}
    for raw in (fallback_ids or ()):
        task, _seed = split_episode_id(str(raw))
        fallback_by_task.setdefault(task, []).append(str(raw))
    full = list(ids)
    used = set(full)
    counts = Counter(split_episode_id(i)[0] for i in ids)
    per_task = max(per_task, max(counts.values()) if counts else 1)
    tasks = list(info.get("episode_tasks") or dict.fromkeys([*fallback_by_task, *counts]))
    if set(counts) - set(tasks):
        raise ValueError("challenge-val includes an undeclared task")
    for task in tasks:
        fallback = iter(fallback_by_task.get(task, []))
        ordinal = 0
        while counts[task] < per_task:
            eid = next(fallback, None)
            if eid is None:
                seed = derive_episode_seed(int(info["base_seed"]),
                                           f"cval-padding:{scope_id}", task, ordinal)
                ordinal += 1
                eid = episode_id(task, seed)
            if eid in used:
                continue
            used.add(eid)
            full.append(eid)
            counts[task] += 1
    table = info.get("challenge_val_episodes")
    if not isinstance(table, dict):
        table = {}
    key = str(scope_id)
    payload = {"episode_ids": full, "per_task": int(per_task)}
    existing = table.get(key)
    if existing is not None:
        if list(existing.get("episode_ids") or []) != full:
            raise RuntimeError(
                f"challenge-val episodes for scope {key} are already "
                f"{existing.get('episode_ids')} and cannot change")
        return full
    table[key] = payload
    info["challenge_val_episodes"] = table
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(info, f, indent=2)
    os.replace(tmp, path)
    return full


def _log_soft_sample_note(message: str) -> None:
    print(f"[sample] {message}")

def prepare_questions(
    dataset_root: str,
    run_dir: str,
    domain: str,
    subset: str,
    num_samples: int,
    sample_seed: Optional[int] = None,
    anchor_ids: Optional[List[str]] = None,
    challenge_ids: Optional[List[str]] = None,
) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """Write questions-only input and retain ground truth in parent memory.

    Returns ``(questions_path, ground_truth_by_id, sample_info)``; ``sample_info``
    is the audit record from :func:`select_samples` (mode/seed/ids).
    """
    dataset, question_id_col, ground_truth_key = load_dataset_frame(
        dataset_root, domain, subset)
    dataset, sample_info = select_samples(
        dataset, question_id_col, num_samples,
        sample_seed=sample_seed, anchor_ids=anchor_ids,
        challenge_ids=challenge_ids,
    )
    return _write_questions(dataset, question_id_col, ground_truth_key, run_dir, sample_info)


def prepare_questions_by_ids(
    dataset_root: str,
    run_dir: str,
    domain: str,
    subset: str,
    question_ids: List[str],
) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """Write questions-only input for an EXPLICIT question-id list.

    The fixed-root evaluation needs a question set no sampling rule can change.
    :func:`select_samples` cannot express that: it always mixes an anchor core
    with a fresh per-genid draw, and it caps the anchor core at
    ``num_samples // 2`` (so 30 anchors silently become 15). This entry point
    pins the set instead -- dataset order, deduplicated, with ids that are
    absent from the pool reported in ``sample_info["missing_ids"]`` rather than
    silently dropped (a silently shorter set would corrupt the comparison it
    exists to enable).

    Returns ``(questions_path, ground_truth_by_id, sample_info)`` with
    ``sample_info["mode"] == "fixed_ids"``.
    """
    dataset, question_id_col, ground_truth_key = load_dataset_frame(
        dataset_root, domain, subset)
    requested = [str(q) for q in (question_ids or [])]
    wanted = set(requested)
    positions: List[int] = []
    seen: Dict[str, int] = {}
    for pos, qid in enumerate(str(v) for v in dataset[question_id_col].tolist()):
        if qid in wanted and qid not in seen:
            seen[qid] = pos
            positions.append(pos)
    selected = dataset.iloc[positions]
    sampled_ids = [str(v) for v in selected[question_id_col].tolist()]
    sample_info = {
        "mode": "fixed_ids",
        "sample_seed": None,
        "anchor_ids": list(sampled_ids),
        "sampled_ids": sampled_ids,
        "requested_ids": requested,
        "missing_ids": [q for q in requested if q not in seen],
    }
    return _write_questions(selected, question_id_col, ground_truth_key,
                            run_dir, sample_info)


def _write_questions(
    dataset,
    question_id_col: str,
    ground_truth_key: str,
    run_dir: str,
    sample_info: Dict[str, Any],
) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """Persist the questions-only CSV; ground truth stays in parent memory."""
    ground_truth_by_id = dict(
        zip(dataset[question_id_col].tolist(), dataset[ground_truth_key].tolist())
    )
    questions = dataset.drop(columns=[ground_truth_key])
    input_dir = os.path.join(run_dir, "input")
    os.makedirs(input_dir, exist_ok=True)
    questions_path = os.path.join(input_dir, "questions.csv")
    questions.to_csv(questions_path, index=False)
    return questions_path, ground_truth_by_id, sample_info


def _sandbox_identity(run_dir: str, run_id: str,
                      expected_owner_uid: Optional[int] = None,
                      setpriv_path: Optional[str] = None) -> Tuple[str, int, int]:
    """Validate the dedicated host identity without mutating the run tree."""
    if os.name != "posix":
        raise RuntimeError("G6b requires a POSIX host with setpriv")

    username = os.environ.get(_SANDBOX_USER_ENV, "").strip()
    if not username:
        raise RuntimeError(
            f"{_SANDBOX_USER_ENV} must name the non-root TaskAgent system user"
        )
    try:
        import pwd
        account = pwd.getpwnam(username)
    except (ImportError, KeyError) as exc:
        raise RuntimeError(f"sandbox user {username!r} does not exist") from exc

    uid, gid = int(account.pw_uid), int(account.pw_gid)
    if uid == 0:
        raise RuntimeError("refusing to run TaskAgent as uid 0")
    current_uid = int(os.geteuid())
    if current_uid not in (0, uid):
        raise RuntimeError(
            "G6b secure launch requires root or the configured sandbox uid"
        )
    setpriv = setpriv_path or shutil.which("setpriv")
    if not setpriv:
        raise RuntimeError("G6b requires the util-linux setpriv executable")
    if expected_owner_uid is not None:
        run_stat = os.lstat(run_dir)
        if run_stat.st_uid != int(expected_owner_uid) or os.path.islink(run_dir):
            raise RuntimeError("G6b task run directory has an unexpected owner or type")

    return setpriv, uid, gid


def _task_setfacl(setfacl: str, fd: int, operation: str, acl: str) -> None:
    result = subprocess.run(
        [setfacl, operation, acl, f"/proc/self/fd/{fd}"],
        pass_fds=(fd,), stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "setfacl failed").strip()
        raise RuntimeError(detail[-2000:])


def _task_open_absolute_parent_dirs(path: str,
                                    allowed_uids: set[int]) -> List[int]:
    """Open every directory before an absolute path's final component."""
    absolute = os.path.abspath(path)
    parts = [part for part in absolute.split(os.sep) if part]
    if not absolute.startswith(os.sep) or len(parts) < 2:
        return []
    root_fd = os.open(os.sep, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    current = root_fd
    parents: List[int] = []
    root_open = True
    try:
        for part in parts[:-1]:
            child = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                dir_fd=current,
            )
            try:
                info = os.fstat(child)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid not in allowed_uids:
                    raise RuntimeError(
                        f"task sandbox ancestor has an unexpected owner or type: {path}"
                    )
            except Exception:
                os.close(child)
                raise
            if root_open:
                os.close(root_fd)
                root_open = False
            parents.append(child)
            current = child
        return parents
    except Exception:
        if root_open:
            os.close(root_fd)
        for fd in parents:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


_TASK_TRAVERSE_LOCK = threading.Lock()
_TASK_TRAVERSE_REFS: Dict[Tuple[int, int, int], int] = {}


def _task_acquire_traverse(
    fds: List[int], setfacl: str, sandbox_uid: int,
) -> List[Tuple[int, Tuple[int, int, int]]]:
    entries: List[Tuple[int, Tuple[int, int, int]]] = []
    try:
        with _TASK_TRAVERSE_LOCK:
            for fd in fds:
                info = os.fstat(fd)
                key = (int(info.st_dev), int(info.st_ino), sandbox_uid)
                if _TASK_TRAVERSE_REFS.get(key, 0) == 0:
                    _task_setfacl(setfacl, fd, "-m", f"u:{sandbox_uid}:x")
                _TASK_TRAVERSE_REFS[key] = _TASK_TRAVERSE_REFS.get(key, 0) + 1
                entries.append((fd, key))
        return entries
    except Exception:
        _task_release_traverse(entries, setfacl, sandbox_uid)
        for fd in fds[len(entries):]:
            try:
                os.close(fd)
            except OSError:
                pass
        raise


def _task_release_traverse(
    entries: List[Tuple[int, Tuple[int, int, int]]],
    setfacl: str,
    sandbox_uid: int,
) -> List[str]:
    errors: List[str] = []
    for fd, key in entries:
        try:
            with _TASK_TRAVERSE_LOCK:
                remaining = _TASK_TRAVERSE_REFS.get(key, 0) - 1
                if remaining <= 0:
                    _TASK_TRAVERSE_REFS.pop(key, None)
                    _task_setfacl(setfacl, fd, "-x", f"u:{sandbox_uid}")
                else:
                    _TASK_TRAVERSE_REFS[key] = remaining
        except Exception as exc:
            errors.append(str(exc))
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    return errors


def _task_walk_tree(root_fd: int, visit: Any, *, reclaim: bool = False) -> None:
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC

    errors: List[str] = []

    def record(action: Any) -> None:
        try:
            action()
        except Exception as exc:
            if not reclaim:
                raise
            errors.append(str(exc))

    def walk(directory_fd: int) -> None:
        try:
            names = os.listdir(directory_fd)
        except OSError as exc:
            if not reclaim:
                raise
            errors.append(str(exc))
            return
        for name in names:
            try:
                info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
            except OSError as exc:
                if not reclaim:
                    raise
                errors.append(str(exc))
                continue
            valid = stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)
            if (stat.S_ISLNK(info.st_mode) or not valid or
                    (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)):
                if reclaim:
                    record(lambda name=name: os.unlink(name, dir_fd=directory_fd))
                    continue
                raise RuntimeError("task run tree contains a link or non-regular entry")
            flags = directory_flags if stat.S_ISDIR(info.st_mode) else file_flags
            try:
                child = os.open(name, flags, dir_fd=directory_fd)
            except OSError as exc:
                if not reclaim:
                    raise
                errors.append(str(exc))
                continue
            try:
                child_info = os.fstat(child)
                if (stat.S_ISDIR(child_info.st_mode) != stat.S_ISDIR(info.st_mode)
                        or (stat.S_ISREG(child_info.st_mode)
                            and child_info.st_nlink != 1)):
                    if reclaim:
                        errors.append("task run tree changed during traversal")
                        continue
                    raise RuntimeError("task run tree changed during traversal")
                if stat.S_ISDIR(child_info.st_mode):
                    walk(child)
                record(lambda: visit(child, child_info))
            finally:
                os.close(child)

    walk(root_fd)
    record(lambda: visit(root_fd, os.fstat(root_fd)))
    if errors:
        raise RuntimeError("; ".join(errors[:5]))


def reconcile_stale_task_acl(setfacl: str, output_dir: str,
                             owner_uid: int, owner_gid: int,
                             sandbox_uid: int) -> None:
    """Revoke task identity access left by a previously killed broker."""
    if os.geteuid() != 0:
        raise RuntimeError("task ACL recovery must run in the root broker")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    output_fd = os.open(output_dir, flags)
    errors: List[str] = []

    def revoke(fd: int, info: os.stat_result) -> None:
        if info.st_uid not in {owner_uid, sandbox_uid}:
            raise RuntimeError("task work tree contains an unexpected owner")
        access = f"u:{sandbox_uid}:---"
        remove = f"u:{sandbox_uid}"
        if stat.S_ISDIR(info.st_mode):
            access += f",d:u:{sandbox_uid}:---"
            remove += f",d:u:{sandbox_uid}"
        _task_setfacl(setfacl, fd, "-m", access)
        if info.st_uid == sandbox_uid:
            os.fchown(fd, owner_uid, owner_gid)
        _task_setfacl(setfacl, fd, "-x", remove)

    try:
        output_info = os.fstat(output_fd)
        if (not stat.S_ISDIR(output_info.st_mode)
                or output_info.st_uid != owner_uid):
            raise RuntimeError("task ACL recovery found an unexpected output root")
        try:
            _task_setfacl(setfacl, output_fd, "-m", f"u:{sandbox_uid}:---")
        except Exception as exc:
            errors.append(str(exc))
        try:
            work_fd = os.open("work", flags, dir_fd=output_fd)
        except FileNotFoundError:
            work_fd = -1
        except Exception as exc:
            errors.append(str(exc))
            work_fd = -1
        if work_fd >= 0:
            try:
                _task_walk_tree(work_fd, revoke, reclaim=True)
            except Exception as exc:
                errors.append(str(exc))
            finally:
                os.close(work_fd)
        try:
            _task_setfacl(setfacl, output_fd, "-x", f"u:{sandbox_uid}")
        except Exception as exc:
            errors.append(str(exc))
    finally:
        os.close(output_fd)
    if errors:
        raise RuntimeError("stale task ACL recovery failed: " + "; ".join(errors[:5]))


def _task_open_beneath(root_fd: int, relative: str, owner_uid: int) -> int:
    parts = [part for part in relative.split(os.sep) if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise RuntimeError("task output path is outside the run directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    current = os.dup(root_fd)
    try:
        for part in parts:
            child = os.open(part, flags, dir_fd=current)
            os.close(current)
            current = child
            info = os.fstat(current)
            if info.st_uid != owner_uid or not stat.S_ISDIR(info.st_mode):
                raise RuntimeError("task output path has an unexpected owner or type")
        return current
    except Exception:
        os.close(current)
        raise


class _TaskRunLease:
    def __init__(self, run_fd: int, output_fd: int, setfacl: str,
                 owner_uid: int, owner_gid: int, sandbox_uid: int,
                 traverse_entries: List[Tuple[int, Tuple[int, int, int]]]) -> None:
        self.run_fd = run_fd
        self.output_fd = output_fd
        self.setfacl = setfacl
        self.owner_uid = owner_uid
        self.owner_gid = owner_gid
        self.sandbox_uid = sandbox_uid
        self.traverse_entries = traverse_entries
        self.closed = False

    @classmethod
    def acquire(cls, setfacl: str, run_dir: str, output_dir: str,
                owner_uid: int, owner_gid: int,
                sandbox_uid: int) -> "_TaskRunLease":
        if os.geteuid() != 0:
            raise RuntimeError("task ACL lease must be created by the root broker")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        run_fd = os.open(run_dir, flags)
        output_fd = -1
        lease = None
        try:
            run_info = os.fstat(run_fd)
            if run_info.st_uid != owner_uid or not stat.S_ISDIR(run_info.st_mode):
                raise RuntimeError("task run directory has an unexpected owner or type")
            relative_output = os.path.relpath(output_dir, run_dir)
            output_fd = _task_open_beneath(run_fd, relative_output, owner_uid)
            ancestor_fds = _task_open_absolute_parent_dirs(run_dir, {0, owner_uid})
            traverse_entries = _task_acquire_traverse(
                ancestor_fds, setfacl, sandbox_uid)
            lease = cls(
                run_fd, output_fd, setfacl, owner_uid, owner_gid, sandbox_uid,
                traverse_entries,
            )
            lease._grant()
            return lease
        except Exception:
            if lease is not None:
                lease.close(strict=False)
            else:
                if output_fd >= 0:
                    os.close(output_fd)
                os.close(run_fd)
            raise

    def _grant(self) -> None:
        def grant_read(fd: int, info: os.stat_result) -> None:
            if info.st_uid != self.owner_uid:
                raise RuntimeError("task run tree contains an unexpected owner")
            permissions = "r-x" if stat.S_ISDIR(info.st_mode) else "r--"
            _task_setfacl(
                self.setfacl, fd, "-m", f"u:{self.sandbox_uid}:{permissions}")
            if stat.S_ISREG(info.st_mode) and os.fstat(fd).st_nlink != 1:
                raise RuntimeError("task run file was hard-linked during ACL grant")

        def grant_write(fd: int, info: os.stat_result) -> None:
            if info.st_uid != self.owner_uid:
                raise RuntimeError("task output tree contains an unexpected owner")
            if stat.S_ISDIR(info.st_mode):
                acl = (f"u:{self.sandbox_uid}:rwx,u:{self.owner_uid}:rwx,"
                       f"d:u:{self.sandbox_uid}:rwx,d:u:{self.owner_uid}:rwx")
            else:
                acl = f"u:{self.sandbox_uid}:rw-,u:{self.owner_uid}:rw-"
            _task_setfacl(self.setfacl, fd, "-m", acl)
            if stat.S_ISREG(info.st_mode) and os.fstat(fd).st_nlink != 1:
                raise RuntimeError("task output file was hard-linked during ACL grant")

        _task_walk_tree(self.run_fd, grant_read)
        _task_walk_tree(self.output_fd, grant_write)
        # NOTE: the run tree gets NO write exception, not even for the CM
        # sidecar — that file lives in the OUTPUT tree now (see
        # ``paths.task_cm_events_path``), so the "a new file here cannot be
        # created" preflight invariant stays absolute.

    def close(self, *, strict: bool = True) -> None:
        if self.closed:
            return
        self.closed = True
        errors: List[str] = []

        def record(action: Any) -> None:
            try:
                action()
            except Exception as exc:  # keep revoking the remainder of the lease
                errors.append(str(exc))

        def remove_output_acl(fd: int, info: os.stat_result) -> None:
            if info.st_uid not in {self.owner_uid, self.sandbox_uid}:
                raise RuntimeError("task output owner changed unexpectedly")
            record(lambda: _task_setfacl(
                self.setfacl, fd, "-x", f"u:{self.owner_uid}"))
            if stat.S_ISDIR(info.st_mode):
                record(lambda: _task_setfacl(
                    self.setfacl, fd, "-x", f"d:u:{self.sandbox_uid}"))
                record(lambda: _task_setfacl(
                    self.setfacl, fd, "-x", f"d:u:{self.owner_uid}"))

        def reclaim(fd: int, info: os.stat_result) -> None:
            if info.st_uid not in {self.owner_uid, self.sandbox_uid}:
                raise RuntimeError("task run owner changed unexpectedly")
            record(lambda: _task_setfacl(
                self.setfacl, fd, "-x", f"u:{self.sandbox_uid}"))
            record(lambda: os.fchown(fd, self.owner_uid, self.owner_gid))

        try:
            record(lambda: _task_walk_tree(
                self.output_fd, remove_output_acl, reclaim=True))
            record(lambda: _task_walk_tree(self.run_fd, reclaim, reclaim=True))
        finally:
            errors.extend(_task_release_traverse(
                self.traverse_entries, self.setfacl, self.sandbox_uid))
            self.traverse_entries = []
            for fd in (self.output_fd, self.run_fd):
                try:
                    os.close(fd)
                except OSError:
                    pass
        if strict and errors:
            raise RuntimeError("task ACL reclaim failed: " + "; ".join(errors[:5]))


def _python_prefix_hint(python_executable: str) -> str:
    try:
        executable = os.path.abspath(python_executable)
        bin_dir = os.path.dirname(executable)
        if os.path.basename(bin_dir) == "bin":
            return os.path.dirname(bin_dir)
    except OSError:
        pass
    return str(getattr(sys, "prefix", "<unknown>"))


def _sandbox_setpriv_command(setpriv: str, uid: int, gid: int,
                             command: List[str]) -> List[str]:
    """Run *command* as the sandbox identity with no residual capabilities."""
    return [
        setpriv,
        "--reuid", str(uid),
        "--regid", str(gid),
        "--clear-groups",
        "--bounding-set=-all",
        "--inh-caps=-all",
        "--ambient-caps=-all",
        "--no-new-privs",
        "--",
        *command,
    ]


def _add_bwrap_empty_parents(command: List[str], path: str, created: set) -> None:
    parent = os.path.dirname(path)
    pending = []
    while parent and parent != "/" and parent not in created:
        pending.append(parent)
        next_parent = os.path.dirname(parent)
        if next_parent == parent:
            break
        parent = next_parent
    for item in reversed(pending):
        command.extend(["--dir", item])
        created.add(item)


def _harness_bwrap_command(
    bwrap: str,
    python_prefix: str,
    run_dir: str,
    output_dir: str,
    read_only_assets: List[str],
    proxy_socket: Optional[str],
    child_command: List[str],
    sandbox_etc_dir: Optional[str] = None,
    proxy_token_fd: Optional[int] = None,
    run_fd: Optional[int] = None,
    output_fd: Optional[int] = None,
) -> List[str]:
    """Build the fixed G6c mount/network policy around the domain harness."""
    if run_fd is None or output_fd is None:
        raise RuntimeError("secure task sandbox requires fixed run/output descriptors")
    if not sandbox_etc_dir:
        raise RuntimeError("secure task sandbox requires a sanitized /etc projection")
    sandbox_etc_dir = validate_sandbox_etc(sandbox_etc_dir)
    command = [
        bwrap, "--die-with-parent", "--new-session",
        "--unshare-all", "--unshare-net", "--cap-drop", "ALL",
        "--hostname", SANDBOX_HOSTNAME,
    ]
    created = {"/"}
    system_roots = ("/usr", "/bin", "/sbin", "/lib", "/lib64")
    for path in system_roots:
        if os.path.exists(path):
            command.extend(["--ro-bind", path, path])
            created.add(path)
    command.extend(["--ro-bind", sandbox_etc_dir, "/etc"])
    created.add("/etc")

    prefix = os.path.realpath(python_prefix)
    if not any(prefix == root or prefix.startswith(root + os.sep)
               for root in system_roots):
        _add_bwrap_empty_parents(command, prefix, created)
        command.extend(["--ro-bind", prefix, prefix])
        created.add(prefix)

    command.extend(["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"])
    created = {path for path in created if not path.startswith("/tmp/")}
    created.add("/tmp")

    _add_bwrap_empty_parents(command, run_dir, created)
    command.extend(["--ro-bind", f"/proc/self/fd/{int(run_fd)}", run_dir])
    created.add(run_dir)
    command.extend(["--bind", f"/proc/self/fd/{int(output_fd)}", output_dir])

    for asset in read_only_assets:
        _add_bwrap_empty_parents(command, asset, created)
        command.extend(["--ro-bind", asset, asset])
        created.add(asset)

    if proxy_socket:
        _add_bwrap_empty_parents(command, proxy_socket, created)
        command.extend(["--ro-bind", proxy_socket, proxy_socket])
    if proxy_token_fd is not None:
        token_path = "/run/rsi-gan/task-proxy-token"
        _add_bwrap_empty_parents(command, token_path, created)
        command.extend(["--ro-bind-data", str(int(proxy_token_fd)), token_path])

    command.extend([
        "--chdir", run_dir,
        "--setenv", "HOME", "/tmp",
        "--setenv", "TMPDIR", "/tmp",
        *child_command,
    ])
    return command


def _sandbox_runtime_preflight(
    setpriv: str,
    uid: int,
    gid: int,
    username: str,
    python_executable: str,
    run_dir: str,
    output_dir: str,
    env: Dict[str, str],
    timeout: int,
    bwrap_path: Optional[str] = None,
    python_prefix: Optional[str] = None,
    read_only_assets: Optional[List[str]] = None,
    proxy_socket: Optional[str] = None,
    sandbox_etc_dir: Optional[str] = None,
    run_fd: Optional[int] = None,
    output_fd: Optional[int] = None,
) -> None:
    """Fail early if the sandbox uid cannot start the selected Python."""
    prefix_hint = python_prefix or _python_prefix_hint(python_executable)
    probe_child = [
        python_executable,
        "-c", _SANDBOX_RUNTIME_PREFLIGHT,
        str(uid),
        str(gid),
        run_dir,
        output_dir,
        "1" if bwrap_path else "0",
    ]
    if bwrap_path:
        if not python_prefix:
            raise RuntimeError("G6c sandbox runtime preflight is missing Python prefix")
        probe_child = _harness_bwrap_command(
            bwrap_path, python_prefix, run_dir, output_dir,
            list(read_only_assets or []), proxy_socket, probe_child,
            sandbox_etc_dir=sandbox_etc_dir,
            run_fd=run_fd, output_fd=output_fd,
        )
    probe_cmd = _sandbox_setpriv_command(setpriv, uid, gid, probe_child)
    descriptor = (
        f"sandbox username={username!r}, uid={uid}, gid={gid}, "
        f"Python executable={python_executable!r}, Python prefix={prefix_hint!r}"
    )
    try:
        probe = subprocess.run(
            probe_cmd,
            cwd="/" if bwrap_path else run_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=max(1, min(int(timeout), 30)),
            pass_fds=((int(run_fd), int(output_fd))
                      if run_fd is not None and output_fd is not None else ()),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"G6b/G6c sandbox runtime preflight failed ({descriptor}): timed out"
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            f"G6b/G6c sandbox runtime preflight failed ({descriptor}): "
            f"could not launch probe: {exc}"
        ) from exc

    stdout = (probe.stdout or "").strip()
    stderr = (probe.stderr or "").strip()
    payload: Dict[str, Any] = {}
    for line in reversed(stdout.splitlines()):
        try:
            candidate = json.loads(line)
        except (TypeError, ValueError):
            continue
        if isinstance(candidate, dict):
            payload = candidate
            break

    prefix = str(payload.get("prefix") or prefix_hint)
    probe_errors = payload.get("errors")
    if isinstance(probe_errors, list):
        reason = "; ".join(str(item) for item in probe_errors if str(item))
    else:
        reason = ""
    if probe.returncode != 0:
        reason = reason or stderr or stdout or f"probe exited with rc={probe.returncode}"
    elif not payload:
        reason = stderr or stdout or "probe returned no diagnostic payload"
    if probe.returncode != 0 or not payload or reason:
        raise RuntimeError(
            f"G6b/G6c sandbox runtime preflight failed ("
            f"sandbox username={username!r}, uid={uid}, gid={gid}, "
            f"Python executable={python_executable!r}, Python prefix={prefix!r}"
            f"): {reason[-2000:]}"
        )


_HARNESS_TIMEOUT_SLACK_S = 900


def harness_total_timeout(domain_cfg: Dict[str, Any], num_samples: int) -> int:
    """Total harness wall budget for one task run -- THE single formula.

    Precedence:

    1. ``harness_timeout_per_sample_s`` -- a SCALED budget, for domains whose
       harness runs one agent SESSION per sample unit and fans every unit out
       over a fixed task list (balrog: ``num_samples`` episodes per task x
       #tasks episodes, each episode = #steps agent sessions). A flat constant
       cannot fit both ``num_samples=1`` and ``num_samples=10``: balrog_babyai
       declared 3600s while one generation is ~10 episodes x up to 60 steps,
       i.e. 600+ LLM calls -- the run was cut mid-episode, the harness exited
       non-zero, and (for the sandboxed balrog domains) NO report was written
       at all. The value means "wall seconds per ONE ``--num_samples`` unit"
       (all tasks' episodes at that episode count), slack added once.
    2. ``harness_timeout_s`` -- an explicit absolute budget (imo_*).
    3. the worst-case serial bound -- every question running its full
       per-question wall budget (``question_timeout_s``, 300s default) plus a
       fixed 900s slack for model warm-up / first call / report writing.

    Shared by BOTH launch sites -- the broker registration (driver, once per
    run) and the outer worker's per-generation harness wait (task_runner) --
    so the two processes can never disagree about the subprocess budget (the
    formula used to live as two hand-copied copies that agreed only by
    coincidence of config: no parent-scored domain declared
    ``harness_timeout_s``).
    """
    per_sample = domain_cfg.get("harness_timeout_per_sample_s")
    if per_sample:
        return int(num_samples) * int(per_sample) + _HARNESS_TIMEOUT_SLACK_S
    declared = domain_cfg.get("harness_timeout_s")
    if declared:
        return int(declared)
    question_timeout_s = int(domain_cfg.get("question_timeout_s") or 300)
    return int(num_samples) * question_timeout_s + _HARNESS_TIMEOUT_SLACK_S


# MIRROR of ``agent/llm.py:LLM_RETRY_MAX_TIME_S`` -- the retry loop's own wall
# window (``backoff.on_exception(max_time=...)``). Duplicated here because the
# framework must not import agent code to validate a framework budget, exactly
# the way ``build._LLM_RETRY_BUDGET_S`` mirrors it for the seat watchdog.
# ``scripts/local/test_step_budget_guard.py`` asserts the two numbers agree, so
# drift fails a test instead of silently reopening the hole below.
STEP_RETRY_WINDOW_S = 900.0


class StepBudgetError(ValueError):
    """A per-child wall budget that cannot fit the retry chain inside it."""


def question_timeout(domain_cfg: Dict[str, Any], *, default: Any = None,
                     llm_client_timeout_s: Any = None) -> int:
    """Resolve the per-child wall budget AND refuse an unsatisfiable one.

    ``domains/harness.py:QUESTION_TIMEOUT`` is applied to ONE sandboxed child
    (``subprocess.run(..., timeout=QUESTION_TIMEOUT)``). For a question domain
    that child answers one question; for a STEP-FANNED episode domain
    (``harness_episode_workers`` declared) it answers one ENV STEP -- and the
    budgets inside it are ``llm_client_timeout_s`` for ONE attempt plus
    ``STEP_RETRY_WINDOW_S`` for the retry loop. An inner budget larger than the
    wrapper hosting it is UNSATISFIABLE, and its failure is invisible: the
    episode is recorded ``aborted`` with ``progression: 0.0``, i.e. a zero that
    reads as bad play.

    Measured 2026-11-26 (``challenge_verify_1126b``): ``balrog_babyai`` inherited
    the 300s default while its step child was allowed 600s per attempt. 5 of 45
    episodes aborted -- every one ``TimeoutExpired: ... /usr/bin/bwrap ...`` --
    and two of them voided a 5-episode evaluation round (40% > the 25% guard), so
    the outer boundary produced ``val_mean: null`` and ``task_val_delta: null``.
    The step mean is ~2.4s (2339.6s / 967 steps), so only a retry CHAIN can reach
    300s: two ~135s upstream attempts fit (270s), three do not (405s).

    SCOPED to ``harness_episode_workers`` domains on purpose. The same inequality
    is also untrue for older question domains (``paper_review`` declares 300s
    with a 600s client budget), but refusing THEM is a separate behavioural
    decision with a far wider blast radius; this guard fires only where one
    number covers an episode's whole step fan-out.
    """
    budget = int(domain_cfg.get("question_timeout_s") or default or 300)
    if not domain_cfg.get("harness_episode_workers"):
        return budget
    try:
        client = float(llm_client_timeout_s
                       if llm_client_timeout_s is not None
                       else os.environ.get("GAN_LLM_TIMEOUT_S", 600))
    except (TypeError, ValueError):
        return budget
    # + one more full attempt: backoff's max_time window starts at the FIRST
    # call, so the final attempt may begin just before the window closes and
    # then run for its own entire client budget.
    need = client + STEP_RETRY_WINDOW_S
    if budget < need:
        raise StepBudgetError(
            f"question_timeout_s={budget}s cannot fit one step child's retry "
            f"chain inside it (llm_client_timeout_s={client:g}s + retry window "
            f"{STEP_RETRY_WINDOW_S:g}s = {need:g}s). The harness kills the child "
            f"before its own LLM call can legally finish, so every retrying step "
            f"becomes an `aborted` episode that reads as a zero. Declare "
            f"question_timeout_s >= {need:g}s (1200 leaves staging/report slack).")
    return budget


def task_llm_call_budget(domain_cfg: Dict[str, Any], num_samples: int,
                         default_calls_per_sample: int) -> int:
    """Task-proxy LLM call budget for ONE harness launch -- THE single formula.

    ``domains.yaml`` ``task_llm_calls_per_sample`` replaces the per-QUESTION
    default for domains whose harness spends many calls per ``--num_samples``
    unit: balrog runs one agent session per EPISODE and every step is a fresh
    session, so one proxy token covers ``episodes x #tasks x #steps`` calls.
    Measured shape of the failure it fixes: with the per-question default
    (64 x num_samples = 128 calls for ``num_samples=2``) the token ran dry a
    few steps into the first episode, the sandboxed step child raised, the
    harness died with rc != 0 and -- for balrog_babyai/balrog_babaisai -- the
    report was skipped entirely, so the generation scored null for a reason
    that looked like "the model played badly".

    Domains without the declaration keep the historical
    ``num_samples * task_llm_max_calls_per_question`` budget EXACTLY.
    """
    per_sample = domain_cfg.get("task_llm_calls_per_sample")
    calls = int(per_sample) if per_sample else int(default_calls_per_sample)
    return max(1, int(num_samples or 1)) * max(1, calls)


def history_window(domain: str) -> Tuple[Optional[int], Optional[int]]:
    """Declared cross-step memory window: ``(messages, max_chars)``.

    Episode domains (balrog) re-render the last N steps into every step's
    payload, because a step child is a fresh process with no conversation
    (upstream kept the same window as real LLM messages). The depth is DECLARED
    in ``domains.yaml`` (``history_messages``, upstream unit = messages; one
    step = 2) so an A/B can turn it off with ONE number instead of a code edit.

    ``(None, None)`` = the domain declares nothing: no CLI arg is sent at all and
    the harness keeps its own in-repo default. Question domains are untouched by
    construction.
    """
    from gan.framework.loader import load_registry, resolve_domain
    domain_cfg = resolve_domain(load_registry(), domain) or {}

    def _int(key):
        raw = domain_cfg.get(key)
        if raw is None:
            return None
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise RuntimeError(
                f"domains.yaml {key} for {domain!r} is not an integer: {raw!r}")
        if value < 0:
            raise RuntimeError(
                f"domains.yaml {key} for {domain!r} must be >= 0 (got {value})")
        return value

    return _int("history_messages"), _int("history_max_chars")


def episode_worker_limit(domain: str, requested: int) -> Optional[int]:
    """Declared cap on PARALLEL EPISODES (``domains.yaml harness_episode_workers``).

    An episode-based domain (balrog) spends one sandboxed child per ENVIRONMENT
    STEP, so N concurrent episodes means N namespace trees at once. The harness
    used to pin the sandboxed path to one episode, which made the evaluator's
    parallel path unreachable; the number therefore belongs to the registry as a
    DECLARATION, not to a hard-coded literal in the harness.

    ``None`` = this domain declares no cap: ``--episode_workers`` is not sent at
    all and the harness keeps its own default (one episode when sandboxed).
    Question-based domains are untouched by construction.
    """
    from gan.framework.loader import load_registry, resolve_domain
    domain_cfg = resolve_domain(load_registry(), domain) or {}
    declared = domain_cfg.get("harness_episode_workers")
    if declared is None:
        return None
    try:
        cap = int(declared)
    except (TypeError, ValueError):
        raise RuntimeError(
            f"domains.yaml harness_episode_workers for {domain!r} is not an integer: "
            f"{declared!r}"
        )
    if cap < 1:
        raise RuntimeError(
            f"domains.yaml harness_episode_workers for {domain!r} must be >= 1 "
            f"(got {cap})"
        )
    return max(1, min(cap, int(requested)))


def effective_token_budget_per_gen(domain_cfg: Dict[str, Any],
                                   cfg: Any) -> Optional[int]:
    """Per-generation token-budget line, resolved per domain (docs/10 §10).

    ``domains.yaml`` ``token_budget_per_gen`` overrides the loop.yaml global
    (``cost.token_budget_per_gen``) when the domain declares one. Resolved
    ONCE in build_gan_loop (which knows the single domain) and threaded
    explicitly to both consumers: the runner's reserved-key clamp ceiling and
    the loop's cost-statement reference line.
    """
    domain_value = domain_cfg.get("token_budget_per_gen")
    if domain_value:
        return int(domain_value)
    global_value = cfg.get("cost.token_budget_per_gen") if cfg is not None else None
    return int(global_value) if global_value else None


def run_harness_and_report(
    python: str,
    run_dir: str,
    domain: str,
    run_id: str,
    subset: str,
    num_samples: int,
    model: str,
    env: Dict[str, str],
    timeout: int,
    questions_path: Optional[str] = None,
    dataset_root: Optional[str] = None,
    scope_id: Optional[str] = None,
    log_path: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
) -> Tuple[int, str]:
    """Run the frozen harness; parent-side reporting happens separately.

    ``reasoning_effort`` rides as a CLI argument (like ``--model``), never the
    env. In broker mode the caller's value is ignored ON PURPOSE: the broker's
    command was fixed at root-side registration from the same models.yaml
    entry, so both paths derive one consistent value by construction.
    """
    broker_socket = env.get("GAN_TASK_BROKER_UNIX")
    if broker_socket:
        outer = env.get("GAN_TASK_BROKER_OUTER")
        if not outer or not scope_id:
            raise RuntimeError("task broker requires an outer id and generation id")
        if (log_path and os.name == "posix" and hasattr(os, "geteuid") and
                os.geteuid() == 0):
            raise RuntimeError("refusing to write a task log from a root broker caller")
        from gan.framework.task_broker import request_task_run
        result = request_task_run(
            broker_socket, int(outer), str(scope_id), int(timeout),
        )
        if log_path:
            rc, output = result
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(
                    f"\n$ task-broker scope={scope_id} domain={domain} "
                    f"(cwd={run_dir}, rc={rc})\n{output[-4000:]}\n"
                )
        return result
    return _run_harness_and_report_local(
        python, run_dir, domain, run_id, subset, num_samples, model, env, timeout,
        questions_path=questions_path, dataset_root=dataset_root,
        scope_id=scope_id, log_path=log_path,
        reasoning_effort=reasoning_effort,
    )


def _run_harness_and_report_local(
    python: str,
    run_dir: str,
    domain: str,
    run_id: str,
    subset: str,
    num_samples: int,
    model: str,
    env: Dict[str, str],
    timeout: int,
    questions_path: Optional[str] = None,
    dataset_root: Optional[str] = None,
    scope_id: Optional[str] = None,
    log_path: Optional[str] = None,
    proxy_socket: Optional[str] = None,
    proxy_token: Optional[str] = None,
    proxy_token_fd: Optional[int] = None,
    expected_owner_uid: Optional[int] = None,
    reasoning_effort: Optional[str] = None,
    sample_seed: Optional[int] = None,
    anchor_ids: Optional[List[str]] = None,
    expected_owner_gid: Optional[int] = None,
    setpriv_path: Optional[str] = None,
    setfacl_path: Optional[str] = None,
    bwrap_path: Optional[str] = None,
    python_prefix: Optional[str] = None,
    sandbox_etc_dir: Optional[str] = None,
    sandbox_profile: Optional[Dict[str, Any]] = None,
    agent_path: str = "./task_agent.py",
    proofs_dname: Optional[str] = None,
    num_workers: int = 5,
) -> Tuple[int, str]:
    """Run a fixed harness command; the privileged broker is its only secure caller.

    Two LLM credential transports, never mixed: ``proxy_token_fd`` (a sealed
    memfd descriptor minted by the root-side task broker) is the SECURE path --
    the token value never appears in argv, only its fixed /run file path does.
    ``proxy_token`` (a plain string, requested via the framework control
    capability) is the LOCAL non-broker transport (developer/test runs without
    the sandbox); a broker launch (``expected_owner_uid`` set) refuses it.

    ``sample_seed``/``anchor_ids`` apply ONLY to the ``dataset_root`` branch
    (domains that score in the harness): the questions read there are sliced by
    the harness itself. In the ``questions_path`` branch the parent already
    applied the selection in :func:`prepare_questions`, so no seed is forwarded
    (a second draw here would re-sample the already-sampled questions).
    """
    harness_args = [
        "-m", "domains.harness",
        "--agent_path", agent_path,
        "--domain", domain,
        "--model", model,
        "--run_id", run_id,
        "--subset", subset,
        "--num_samples", str(num_samples),
        "--num_workers", str(num_workers),
    ]
    # PARALLEL EPISODES (P2-16): the cap is DECLARED per domain in domains.yaml
    # and crosses as an explicit CLI arg -- never as an env variable, and never
    # as a literal inside the harness (that is what made the whole capability
    # unreachable in the sandboxed path).
    episode_workers = episode_worker_limit(domain, num_workers)
    if episode_workers is not None:
        harness_args.extend(["--episode_workers", str(episode_workers)])
    # CROSS-STEP MEMORY (方案 a): same declared-budget pattern -- the depth is a
    # registry declaration, crosses as an explicit CLI arg, never as a literal
    # inside the domain harness.
    history_messages, history_max_chars = history_window(domain)
    if history_messages is not None:
        harness_args.extend(["--history_messages", str(history_messages)])
    if history_max_chars is not None:
        harness_args.extend(["--history_max_chars", str(history_max_chars)])
    if reasoning_effort:
        # Explicit CLI transport (mirrors --model); never an env variable.
        harness_args.extend(["--reasoning_effort", str(reasoning_effort)])
    proxy_socket = proxy_socket or env.get("GAN_LLM_PROXY_UNIX")
    if proxy_socket and proxy_token_fd is None and proxy_token is None:
        if not scope_id:
            raise RuntimeError("LLM proxy task scope requires a generation id")
        control_token = env.get("GAN_PROXY_CONTROL_TOKEN")
        if not control_token:
            raise RuntimeError("LLM proxy task scope requires framework control capability")
        from gan.framework.llm_proxy import request_task_token
        # Local non-broker transport (taskchain / developer paths, no broker
        # config): scope the token exactly like the broker issues it --
        # wall budget + per-question call budget (the same loop.yaml key the
        # driver reads for the broker) + the uid the sandboxed child will
        # drop to (it is the peer that presents the token to the proxy).
        import pwd as _pwd
        _sandbox_name = os.environ.get(_SANDBOX_USER_ENV, "").strip()
        _peer_uid = (_pwd.getpwnam(_sandbox_name).pw_uid
                     if _sandbox_name else os.getuid())
        from gan.framework.loader import load_gan_loop_config as _load_cfg
        _calls_per_q = int(_load_cfg().get(
            "loop.task_llm_max_calls_per_question", 64))
        # SAME formula the root-side broker uses (task_llm_call_budget): a
        # domain that spends many calls per sample unit (balrog) declares
        # ``task_llm_calls_per_sample``, so this local path cannot starve the
        # run either -- the two launch sites must never disagree.
        from gan.framework.loader import load_registry as _load_reg, resolve_domain as _resolve
        _domain_cfg = _resolve(_load_reg(), domain)
        proxy_token = request_task_token(
            proxy_socket, control_token, str(scope_id), model,
            ttl_s=float(timeout) + 60.0,
            max_calls=task_llm_call_budget(_domain_cfg, num_samples, _calls_per_q),
            peer_uid=int(_peer_uid))
    needs_sandbox_identity = questions_path is not None or (
        domain in _SANDBOXED_HARNESS_DOMAINS and dataset_root is not None
    )
    if needs_sandbox_identity:
        harness_args.extend(["--output_dir", "/proc/self/cwd/outputs"])

    def child_path(path: str) -> str:
        absolute = os.path.realpath(os.path.abspath(path))
        run_root = os.path.realpath(run_dir)
        # The broker enters run_dir before setpriv. Keep private ancestors
        # closed while letting the sandbox resolve its authorized run copy.
        if (needs_sandbox_identity and
                os.path.commonpath([run_root, absolute]) == run_root):
            return os.path.join("/proc/self/cwd", os.path.relpath(absolute, run_root))
        return absolute

    if questions_path:
        harness_args.extend(["--questions_path", child_path(questions_path)])
    elif dataset_root:
        # Compatibility path for domains with their own evaluator/harness.
        harness_args.extend(["--dataset_root", child_path(dataset_root)])
        if sample_seed is not None:
            harness_args.extend(["--sample_seed", str(int(sample_seed))])
        # ANCHORS ARE INDEPENDENT OF THE ROTATING SEED. The fixed-root
        # evaluation sends a frozen (task, seed) list with NO rotating half
        # (``sample_seed`` None) and must still reach the harness. Nesting this
        # inside the ``sample_seed is not None`` branch silently dropped EVERY
        # evaluation episode: measured 2026-11-05 (balrog_feval_1105) the plan
        # came out ``episodes=5 anchors=0`` with ``id: null``, i.e. five
        # time-seeded random episodes -- an INCOMPARABLE evaluation round that
        # still looked healthy (rc=0, report written, val_mean stamped).
        if anchor_ids:
            harness_args.extend(["--anchor_ids", ",".join(str(a) for a in anchor_ids)])
    if proofs_dname:
        harness_args.extend(["--proofs_dname", child_path(proofs_dname)])
    if proxy_token_fd is not None:
        harness_args.extend([
            "--proxy_socket", os.path.abspath(proxy_socket),
            "--proxy_token_file", "/run/rsi-gan/task-proxy-token",
        ])
    elif proxy_token is not None:
        harness_args.extend([
            "--proxy_socket", os.path.abspath(proxy_socket),
            "--proxy_token", proxy_token,
        ])

    broker_launch = expected_owner_uid is not None
    secure_launch = needs_sandbox_identity or broker_launch
    child_env = _task_safe_env(env)
    child_env["PATH"] = _child_path_with_venv_bin(
        child_env, os.path.realpath(sys.prefix))
    if needs_sandbox_identity and not broker_launch:
        child_env["PYTHONPATH"] = "/proc/self/cwd"
    lease = None
    primary_error: Optional[BaseException] = None
    try:
        if secure_launch:
            if (os.name == "posix" and hasattr(os, "geteuid") and
                    os.geteuid() == 0 and not broker_launch and
                    domain not in _SANDBOXED_HARNESS_DOMAINS):
                raise RuntimeError(
                    "refusing to launch a domain harness as root outside the secure task broker"
                )
            if broker_launch and proxy_token_fd is None:
                raise RuntimeError(
                    "secure task broker launch requires a sealed proxy token descriptor")
            identity_kwargs = (
                {"setpriv_path": setpriv_path} if setpriv_path is not None else {}
            )
            setpriv, uid, gid = _sandbox_identity(
                run_dir, run_id, expected_owner_uid=expected_owner_uid,
                **identity_kwargs,
            )
            python_executable = python if os.path.isabs(python) else shutil.which(python)
            if not python_executable:
                raise RuntimeError(f"G6b cannot resolve Python executable: {python}")
            output_dir = os.path.join(run_dir, "outputs", run_id)
            if broker_launch:
                if (expected_owner_gid is None or not setfacl_path or not bwrap_path or
                        not python_prefix or not sandbox_etc_dir
                        or not isinstance(sandbox_profile, dict)):
                    raise RuntimeError("secure task broker is missing G6b/G6c configuration")
                if (sandbox_profile.get("network") != "none" or
                        sandbox_profile.get("gpu") != "none" or
                        not isinstance(sandbox_profile.get("read_only_assets"), list)):
                    raise RuntimeError("secure task broker received an invalid sandbox profile")
                lease = _TaskRunLease.acquire(
                    str(setfacl_path), run_dir, output_dir,
                    int(expected_owner_uid), int(expected_owner_gid), uid,
                )
            harness_child = [python_executable, *harness_args]
            if broker_launch:
                harness_child = _harness_bwrap_command(
                    str(bwrap_path), str(python_prefix), run_dir, output_dir,
                    list(sandbox_profile["read_only_assets"]), proxy_socket,
                    harness_child, sandbox_etc_dir=sandbox_etc_dir,
                    proxy_token_fd=proxy_token_fd,
                    run_fd=lease.run_fd, output_fd=lease.output_fd,
                )
            if broker_launch or questions_path is not None:
                harness_cmd = _sandbox_setpriv_command(
                    setpriv, uid, gid, harness_child,
                )
            else:
                # These domains already isolate their worker internally; keep
                # their established non-broker identity-launch contract.
                harness_cmd = [
                    setpriv,
                    "--reuid", str(uid),
                    "--regid", str(gid),
                    "--clear-groups",
                    "--no-new-privs",
                    "--",
                    *harness_child,
                ]
            username = os.environ.get(_SANDBOX_USER_ENV, "").strip()
            _sandbox_runtime_preflight(
                setpriv, uid, gid, username, python_executable,
                run_dir, output_dir, child_env, timeout,
                bwrap_path=str(bwrap_path) if broker_launch else None,
                python_prefix=str(python_prefix) if broker_launch else None,
                read_only_assets=(list(sandbox_profile["read_only_assets"])
                                  if broker_launch else None),
                proxy_socket=proxy_socket if broker_launch else None,
                sandbox_etc_dir=sandbox_etc_dir if broker_launch else None,
                run_fd=lease.run_fd if lease is not None else None,
                output_fd=lease.output_fd if lease is not None else None,
            )
        else:
            if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() == 0:
                raise RuntimeError(
                    "refusing to launch a domain harness as root outside the secure task broker"
                )
            harness_cmd = [python, *harness_args]

        inherited_fds = []
        if proxy_token_fd is not None:
            # bwrap --ro-bind-data reads from the descriptor's current offset.
            # A generation and its imo_proof grading pass intentionally reuse
            # one sealed memfd, so rewind it before every harness launch.
            os.lseek(int(proxy_token_fd), 0, os.SEEK_SET)
            inherited_fds.append(int(proxy_token_fd))
        if lease is not None:
            inherited_fds.extend([lease.run_fd, lease.output_fd])
        proc = subprocess.run(
            harness_cmd, cwd="/" if broker_launch else run_dir,
            env=child_env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
            pass_fds=tuple(inherited_fds),
        )
        out = proc.stdout or ""
        if log_path:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(
                    f"\n$ {' '.join(harness_cmd)} (cwd={run_dir})\n{out[-4000:]}\n"
                )
        return proc.returncode, out
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        if lease is not None:
            try:
                lease.close()
            except Exception as reclaim_error:
                if primary_error is None:
                    raise
                raise RuntimeError(
                    "domain harness failed and task ACL reclaim also failed: "
                    f"{type(primary_error).__name__}: {primary_error}; {reclaim_error}"
                ) from primary_error



def _prepare_harness_output_dir(
    run_dir: str,
    run_id: str,
    expected_owner_uid: Optional[int] = None,
    expected_owner_gid: Optional[int] = None,
) -> str:
    """Create one harness output directory without following task-owned links."""
    output_dir = os.path.join(run_dir, "outputs", run_id)
    if expected_owner_uid is None:
        os.makedirs(output_dir, exist_ok=True)
        return output_dir
    if expected_owner_gid is None:
        raise RuntimeError("secure harness output creation requires the owner gid")
    if not run_id or os.path.basename(run_id) != run_id:
        raise RuntimeError(f"invalid harness run id: {run_id!r}")

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    run_fd = os.open(run_dir, flags)
    outputs_fd = -1
    child_fd = -1
    try:
        run_info = os.fstat(run_fd)
        if run_info.st_uid != int(expected_owner_uid):
            raise RuntimeError("secure harness run directory has an unexpected owner")
        outputs_fd = os.open("outputs", flags, dir_fd=run_fd)
        outputs_info = os.fstat(outputs_fd)
        if outputs_info.st_uid != int(expected_owner_uid):
            raise RuntimeError("secure harness outputs directory has an unexpected owner")
        try:
            os.mkdir(run_id, mode=0o700, dir_fd=outputs_fd)
            created = True
        except FileExistsError:
            created = False
        child_fd = os.open(run_id, flags, dir_fd=outputs_fd)
        child_info = os.fstat(child_fd)
        allowed_uids = {int(expected_owner_uid)}
        if created:
            allowed_uids.add(0)
        if child_info.st_uid not in allowed_uids:
            raise RuntimeError("secure harness output directory has an unexpected owner")
        if created:
            os.fchown(child_fd, int(expected_owner_uid), int(expected_owner_gid))
            os.fchmod(child_fd, 0o700)
    finally:
        for fd in (child_fd, outputs_fd, run_fd):
            if fd >= 0:
                os.close(fd)
    return output_dir


def _write_proofgrader_shim(
    run_dir: str,
    expected_owner_uid: Optional[int] = None,
    expected_owner_gid: Optional[int] = None,
) -> str:
    """Create a framework-owned grader entry point inside the run copy."""
    runtime_dir = os.path.join(run_dir, ".gan_runtime")
    shim_path = os.path.join(runtime_dir, "proofgrader_task_agent.py")
    if expected_owner_uid is None:
        os.makedirs(runtime_dir, exist_ok=True)
        with open(shim_path, "w", encoding="utf-8") as stream:
            stream.write("from proofgrader.task_agent import TaskAgent\n")
        os.chmod(shim_path, 0o644)
        return "./.gan_runtime/proofgrader_task_agent.py"
    if expected_owner_gid is None:
        raise RuntimeError("secure proofgrader shim creation requires the owner gid")

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    runtime_fd = os.open(runtime_dir, flags)
    shim_fd = -1
    try:
        runtime_info = os.fstat(runtime_fd)
        if runtime_info.st_uid != int(expected_owner_uid):
            raise RuntimeError("proofgrader runtime directory has an unexpected owner")
        try:
            shim_fd = os.open(
                "proofgrader_task_agent.py",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=runtime_fd,
            )
        except FileExistsError as exc:
            raise RuntimeError("proofgrader shim path already exists") from exc
        shim_info = os.fstat(shim_fd)
        if not stat.S_ISREG(shim_info.st_mode) or shim_info.st_nlink != 1:
            raise RuntimeError("proofgrader shim has an unexpected type or link count")
        if shim_info.st_uid not in {0, int(expected_owner_uid)}:
            raise RuntimeError("proofgrader shim has an unexpected owner")
        payload = b"from proofgrader.task_agent import TaskAgent\n"
        offset = 0
        while offset < len(payload):
            written = os.write(shim_fd, payload[offset:])
            if written <= 0:
                raise OSError("short write while creating proofgrader shim")
            offset += written
        os.fchown(shim_fd, int(expected_owner_uid), int(expected_owner_gid))
        os.fchmod(shim_fd, 0o644)
    finally:
        if shim_fd >= 0:
            os.close(shim_fd)
        os.close(runtime_fd)
    return "./.gan_runtime/proofgrader_task_agent.py"


def _write_challenge_adjudicator_shim(
    run_dir: str,
    expected_owner_uid: Optional[int] = None,
    expected_owner_gid: Optional[int] = None,
) -> str:
    """Create the fixed adjudicator entry point with the grader's ownership rules."""
    grader_shim = _write_proofgrader_shim(
        run_dir, expected_owner_uid=expected_owner_uid,
        expected_owner_gid=expected_owner_gid)
    shim_path = os.path.join(run_dir, ".gan_runtime", "challenge_agent.py")
    if expected_owner_uid is None:
        with open(shim_path, "w", encoding="utf-8") as stream:
            stream.write("from proofgrader.challenge_agent import TaskAgent\n")
        os.chmod(shim_path, 0o644)
    else:
        # The proofgrader helper already validated and created the private
        # runtime directory. Replace a framework-created sibling using the same
        # owner/mode contract; task-controlled links are rejected.
        if os.path.lexists(shim_path):
            raise RuntimeError("challenge adjudicator shim path already exists")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        fd = os.open(shim_path, flags, 0o600)
        try:
            os.fchown(fd, int(expected_owner_uid), int(expected_owner_gid))
            payload = b"from proofgrader.challenge_agent import TaskAgent\n"
            if os.write(fd, payload) != len(payload):
                raise OSError("short write while creating challenge adjudicator shim")
            os.fchmod(fd, 0o644)
        finally:
            os.close(fd)
    # The ordinary grader shim is unused in this scope. Removing it avoids
    # exposing a second entry point while preserving the validated directory.
    try:
        os.remove(os.path.join(run_dir, grader_shim.removeprefix("./")))
    except OSError:
        pass
    return "./.gan_runtime/challenge_agent.py"


def _require_sandboxable_proofgrader(
    module: str = "proofgrader.task_agent",
    trusted_prefix: Optional[str] = None,
    expected_protocol: Optional[int] = None,
) -> None:
    """Require a proofgrader entry point to live inside the trusted prefix."""
    try:
        spec = importlib.util.find_spec(module)
    except (ImportError, ModuleNotFoundError, ValueError) as exc:
        raise RuntimeError(f"{module} is not importable") from exc
    origin = os.path.realpath(str(spec.origin or "")) if spec else ""
    prefix = os.path.realpath(trusted_prefix or sys.prefix)
    trusted_roots = (prefix, os.path.realpath("/usr"))
    try:
        trusted = bool(origin) and any(
            os.path.commonpath([root, origin]) == root
            for root in trusted_roots
        )
    except ValueError:
        trusted = False
    if not trusted:
        raise RuntimeError(
            f"{module} must be installed inside the trusted Python "
            "environment; editable source outside the sandbox is refused "
            f"(origin={origin or '<missing>'!r}, trusted_prefix={prefix!r}, "
            f"broker_prefix={os.path.realpath(sys.prefix)!r})"
        )
    if expected_protocol is not None:
        with open(origin, "r", encoding="utf-8") as stream:
            tree = ast.parse(stream.read())
        marker = next((node.value.value for node in tree.body
                       if isinstance(node, ast.Assign)
                       and any(isinstance(target, ast.Name)
                               and target.id == "JUDGE_PROTOCOL_VERSION"
                               for target in node.targets)
                       and isinstance(node.value, ast.Constant)), None)
        if type(marker) is not int or marker != expected_protocol:
            raise RuntimeError(
                "installed challenge adjudicator protocol is stale; rebuild and "
                "reinstall proofgrader into the trusted Python environment")


def _open_grading_output(path: str, expected_owner_uid: Optional[int]) -> int:
    """Open one reclaimed grading output without following task-owned links."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise RuntimeError(f"grading output has an unexpected type: {path}")
        if expected_owner_uid is not None and info.st_uid != int(expected_owner_uid):
            raise RuntimeError(f"grading output has an unexpected owner: {path}")
        return fd
    except Exception:
        os.close(fd)
        raise


def _imo_proof_grading_output_error(
    grading_dir: str,
    expected_owner_uid: Optional[int],
) -> Optional[str]:
    """Reject unusable grading output, but allow explicit missing rows."""
    predictions_path = os.path.join(grading_dir, "predictions.csv")
    try:
        predictions_fd = _open_grading_output(predictions_path, expected_owner_uid)
    except FileNotFoundError:
        return "proof grader did not produce predictions.csv"
    try:
        with os.fdopen(predictions_fd, "r", encoding="utf-8", newline="") as stream:
            predictions_fd = -1
            grades = pd.read_csv(stream, dtype=str, keep_default_na=False)
    finally:
        if predictions_fd >= 0:
            os.close(predictions_fd)
    if "prediction" not in grades.columns or len(grades) == 0:
        return "proof grader produced no grading labels"
    grades["prediction"] = grades["prediction"].astype(str).str.strip().str.lower()
    # Numeric 0-7 is canonical. Legacy labels remain readable so deployment of
    # the new package cannot turn an older installed grader into a batch failure.
    allowed = {str(i) for i in range(8)} | {
        "incorrect", "partial", "almost", "correct",
    }
    missing = {"", "none", "null", "nan"}
    observed = [value for value in grades["prediction"] if value not in missing]
    if not observed:
        return "proof grader produced no grading labels"
    invalid = sorted({value for value in observed if value not in allowed})
    if invalid:
        return f"proof grader produced invalid labels: {invalid[:3]}"
    return None


def _imo_proof_generation_output_error(
    predictions_dir: str,
    expected_owner_uid: Optional[int],
) -> Optional[str]:
    """Reject an empty batch, while preserving non-empty partial proof batches."""
    predictions_path = os.path.join(predictions_dir, "predictions.csv")
    try:
        predictions_fd = _open_grading_output(
            predictions_path, expected_owner_uid,
        )
    except FileNotFoundError:
        return "proof generation did not produce predictions.csv"
    try:
        with os.fdopen(predictions_fd, "r", encoding="utf-8", newline="") as stream:
            predictions_fd = -1
            predictions = pd.read_csv(stream, dtype=str, keep_default_na=False)
    finally:
        if predictions_fd >= 0:
            os.close(predictions_fd)
    if "prediction" not in predictions.columns or len(predictions) == 0:
        return "proof generation produced no predictions"
    blank_count = sum(
        1 for value in predictions["prediction"]
        if not isinstance(value, str) or not value.strip()
    )
    if blank_count == len(predictions):
        return "proof generation produced no non-blank predictions"
    return None


def _prepare_imo_proof_grading_input(
    predictions_dir: str,
    run_dir: str,
    run_id: str,
    dataset_root: str,
    subset: str,
    expected_owner_uid: Optional[int],
    expected_owner_gid: Optional[int],
) -> str:
    """Join task predictions with trusted proof metadata for the grader only."""
    predictions_path = os.path.join(predictions_dir, "predictions.csv")
    predictions_fd = _open_grading_output(predictions_path, expected_owner_uid)
    try:
        with os.fdopen(predictions_fd, "r", encoding="utf-8", newline="") as stream:
            predictions_fd = -1
            predictions = pd.read_csv(stream, dtype=str, keep_default_na=False)
    finally:
        if predictions_fd >= 0:
            os.close(predictions_fd)

    dataset, question_id_col, ground_truth_key = load_dataset_frame(
        dataset_root, "imo_proof", subset,
    )
    required = {
        question_id_col, "Problem", ground_truth_key, "Grading guidelines",
    }
    missing_columns = sorted(required - set(dataset.columns))
    if missing_columns:
        raise RuntimeError(
            f"trusted imo_proof dataset is missing columns: {missing_columns}"
        )
    if question_id_col not in predictions.columns or "prediction" not in predictions.columns:
        raise RuntimeError("proof predictions are missing id or prediction columns")

    predictions = predictions[[question_id_col, "prediction"]].copy()
    predictions[question_id_col] = predictions[question_id_col].astype(str)
    if predictions[question_id_col].duplicated().any():
        raise RuntimeError("proof predictions contain duplicate question ids")

    trusted = dataset.copy()
    trusted[question_id_col] = trusted[question_id_col].astype(str)
    if trusted[question_id_col].duplicated().any():
        raise RuntimeError("trusted imo_proof dataset contains duplicate question ids")
    trusted = trusted.set_index(question_id_col, drop=False)
    prediction_ids = predictions[question_id_col].tolist()
    missing_ids = [qid for qid in prediction_ids if qid not in trusted.index]
    if missing_ids:
        raise RuntimeError(
            f"proof predictions contain ids outside trusted subset {subset!r}: "
            f"{missing_ids[:3]}"
        )

    grading_input = trusted.loc[prediction_ids].reset_index(drop=True)
    grading_input = grading_input.drop(columns=["prediction"], errors="ignore")
    grading_input["prediction"] = predictions["prediction"].tolist()

    grading_input_root = os.path.join(run_dir, "input")
    input_root_created = False
    try:
        os.mkdir(grading_input_root, mode=0o755)
        input_root_created = True
    except FileExistsError:
        pass
    grading_input_dir = os.path.join(
        grading_input_root, f"{run_id}_proof_grading",
    )
    if os.path.lexists(grading_input_dir):
        raise RuntimeError(
            f"proof grading input path already exists: {grading_input_dir}"
        )
    os.mkdir(grading_input_dir, mode=0o755)
    grading_input_path = os.path.join(grading_input_dir, "predictions.csv")
    grading_input.to_csv(grading_input_path, index=False)
    source_manifest = {
        "requested_total": int(len(predictions)),
        "question_ids_ungraded": [
            str(qid) for qid, value in zip(
                predictions[question_id_col], predictions["prediction"]
            ) if not str(value).strip()
        ],
    }
    manifest_path = os.path.join(grading_input_dir, "source_manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as stream:
        json.dump(source_manifest, stream, ensure_ascii=False, indent=2)
    if expected_owner_uid is not None:
        if input_root_created:
            os.chown(
                grading_input_root,
                int(expected_owner_uid), int(expected_owner_gid),
                follow_symlinks=False,
            )
        os.chown(
            grading_input_dir, int(expected_owner_uid), int(expected_owner_gid),
            follow_symlinks=False,
        )
        os.chown(
            grading_input_path, int(expected_owner_uid), int(expected_owner_gid),
            follow_symlinks=False,
        )
        os.chown(
            manifest_path, int(expected_owner_uid), int(expected_owner_gid),
            follow_symlinks=False,
        )
    os.chmod(grading_input_dir, 0o755)
    os.chmod(grading_input_path, 0o644)
    os.chmod(manifest_path, 0o644)
    return grading_input_dir


def run_imo_proof_grading(
    python: str,
    run_dir: str,
    run_id: str,
    num_samples: int,
    model: str,
    env: Dict[str, str],
    timeout: int,
    proxy_socket: str,
    proxy_token: Optional[str] = None,
    log_path: Optional[str] = None,
    reasoning_effort: Optional[str] = None,
    proxy_token_fd: Optional[int] = None,
    expected_owner_uid: Optional[int] = None,
    expected_owner_gid: Optional[int] = None,
    setpriv_path: Optional[str] = None,
    setfacl_path: Optional[str] = None,
    bwrap_path: Optional[str] = None,
    python_prefix: Optional[str] = None,
    sandbox_etc_dir: Optional[str] = None,
    sandbox_profile: Optional[Dict[str, Any]] = None,
    num_workers: int = 5,
    dataset_root: Optional[str] = None,
    subset: str = "",
) -> Tuple[int, str]:
    """Grade generated proofs through the same scoped, sandboxed task path."""
    predictions_dir = os.path.join(run_dir, "outputs", run_id)
    generation_error = _imo_proof_generation_output_error(
        predictions_dir, expected_owner_uid,
    )
    if generation_error:
        return 1, f"[imo_proof_generation_error] {generation_error}"
    if not dataset_root:
        raise RuntimeError("imo_proof grading requires a trusted dataset root")
    grading_input_dir = _prepare_imo_proof_grading_input(
        predictions_dir,
        run_dir,
        run_id,
        dataset_root,
        subset,
        expected_owner_uid,
        expected_owner_gid,
    )
    _require_sandboxable_proofgrader(trusted_prefix=python_prefix)
    grading_run_id = f"{run_id}_proof_grading"
    _prepare_harness_output_dir(
        run_dir, grading_run_id,
        expected_owner_uid=expected_owner_uid,
        expected_owner_gid=expected_owner_gid,
    )
    agent_path = _write_proofgrader_shim(
        run_dir,
        expected_owner_uid=expected_owner_uid,
        expected_owner_gid=expected_owner_gid,
    )
    grading_env = dict(env)
    grading_env.pop("GAN_TASK_BRIEF", None)
    rc, output = _run_harness_and_report_local(
        python,
        run_dir,
        "imo_proof_grading",
        grading_run_id,
        "",
        num_samples,
        model,
        grading_env,
        timeout,
        # ``proofs_dname`` supplies the rows; dataset_root deliberately selects
        # the sandboxed-agent path, where task_worker provides the scoped relay.
        dataset_root=run_dir,
        proxy_socket=proxy_socket,
        proxy_token=proxy_token,
        proxy_token_fd=proxy_token_fd,
        log_path=log_path,
        reasoning_effort=reasoning_effort,
        expected_owner_uid=expected_owner_uid,
        expected_owner_gid=expected_owner_gid,
        setpriv_path=setpriv_path,
        setfacl_path=setfacl_path,
        bwrap_path=bwrap_path,
        python_prefix=python_prefix,
        sandbox_etc_dir=sandbox_etc_dir,
        sandbox_profile=sandbox_profile,
        agent_path=agent_path,
        proofs_dname=grading_input_dir,
        num_workers=num_workers,
    )
    if rc != 0:
        return rc, output

    grading_dir = os.path.join(run_dir, "outputs", grading_run_id)
    grading_error = _imo_proof_grading_output_error(
        grading_dir, expected_owner_uid,
    )
    if grading_error:
        return 1, f"{output}\n[imo_proof_grading_error] {grading_error}"
    src = os.path.join(grading_dir, "report.json")
    if os.path.lexists(src):
        raise RuntimeError(f"imo_proof grading report path already exists: {src}")
    from domains.imo.proof_eval import report_proof_grading
    source_manifest = {}
    manifest_path = os.path.join(grading_input_dir, "source_manifest.json")
    with open(manifest_path, "r", encoding="utf-8") as stream:
        source_manifest = json.load(stream)
    report_proof_grading(
        grading_dir,
        source_requested_total=source_manifest.get("requested_total"),
        source_question_ids_ungraded=source_manifest.get("question_ids_ungraded"),
    )
    dst = os.path.join(predictions_dir, "report.json")
    if not os.path.isfile(src):
        raise RuntimeError(f"imo_proof grading report is missing: {src}")
    src_info = os.lstat(src)
    if not stat.S_ISREG(src_info.st_mode) or src_info.st_nlink != 1:
        raise RuntimeError("imo_proof grading report has an unexpected type or link count")
    if expected_owner_uid is not None:
        os.chown(
            src, int(expected_owner_uid), int(expected_owner_gid),
            follow_symlinks=False,
        )
    os.chmod(src, 0o644)
    os.replace(src, dst)
    return rc, output


def write_parent_report(
    predictions_path: str,
    report_path: str,
    domain: str,
    ground_truth_by_id: Dict[str, Any],
) -> Dict[str, Any]:
    """Score prediction-only output and persist the existing report schema."""
    from domains.report import compute_report_from_predictions

    predictions = pd.read_csv(predictions_path, dtype=str)
    report = compute_report_from_predictions(
        predictions, domain, ground_truth_by_id,
    )
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=4)
    return report


def run_existing_domain_report(domain: str, dname: str, model: str) -> Optional[Dict[str, Any]]:
    """Call the existing independent-domain report entry point in this parent."""
    if domain == "imo_proof":
        # GAN mode completes proof grading inside the privileged task broker;
        # never fall back to the legacy in-process proofgrader path here.
        return read_report(os.path.join(dname, "report.json"))
    elif "balrog" in domain:
        from domains.balrog.eval import report_balrog
        report_balrog(output_dir=dname)
    elif "genesis" in domain:
        from domains.genesis.eval import report_genesis
        report_genesis(output_dir=dname)
    return read_report(os.path.join(dname, "report.json"))


def read_report(report_path: str) -> Optional[Dict[str, Any]]:
    if not os.path.exists(report_path):
        return None
    try:
        with open(report_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def extract_score(report: Optional[Dict[str, Any]], score_key: str,
                  domain: Optional[str] = None,
                  score_divisor: Optional[float] = None) -> Optional[float]:
    """Numeric objective score, or None when absent/NaN.

    ``score_divisor`` is the domain's DECLARED report scale
    (``domains.yaml score_divisor``, e.g. 100 for a 0-100 percentage): the
    framework must not hard-code a domain SET here, because a domain added
    later would silently keep a 0-100 value where every other domain scores
    0-1 (P1-7). ``domain`` stays as a deprecated fallback for callers that
    still pass it without the divisor.
    """
    if not isinstance(report, dict) or not score_key:
        return None
    val = report.get(score_key)
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    divisor = score_divisor
    if divisor is None:
        divisor = 100.0 if domain in _SANDBOXED_BALROG_DOMAINS else 1.0
    try:
        divisor = float(divisor)
    except (TypeError, ValueError):
        divisor = 1.0
    if divisor and divisor != 1.0:
        f /= divisor
    return f


# -- objective contract / coverage facts ------------------------------------
def _normalize(value: Any, contract: Dict[str, Any]) -> str:
    if value is None:
        return ""
    s = str(value)
    if contract.get("strip", True):
        s = s.strip()
    if contract.get("case_insensitive", True):
        s = s.lower()
    return s


_UNIVERSAL_RESPONSE_CONTRACT = (
    "The response must contain the complete final answer from your prior work.")


def derive_response_contract(domain: Optional[str],
                             domain_cfg: Optional[Dict[str, Any]]) -> str:
    """The framework-owned final-answer requirement, as ONE sentence.

    Single source for BOTH consumers: the task child's explicit output-contract
    section (assembled instruction) and the format-repair turn. Derivation:

    - ``output_contract.kind == "label"`` (domains.yaml) -> the label list,
      so the repair turn and the main prompt name the SAME vocabulary the
      online scorer matches against;
    - domains whose prediction is NOT the response text (polyglot: the
      workspace diff is the deliverable) get their prediction-source fact —
      the old universal "return the COMPLETE final answer" pushed polyglot
      into re-pasting whole diffs and tripping finish_reason=length;
    - everything else -> the universal sentence (fail-open: a domain with no
      contract still gets an explicit requirement).
    """
    cfg = domain_cfg or {}
    contract = cfg.get("output_contract") or {}
    if contract.get("kind") == "label":
        labels = [str(a) for a in (contract.get("allowed_labels") or [])
                  if str(a).strip()]
        if labels:
            return ("The response must be exactly one of: "
                    + " / ".join(labels) + ".")
    if contract.get("kind") == "action":
        # EPISODE domains (balrog): the prediction is one environment ACTION per
        # step, and the vocabulary is the env's ``language_action_space`` --
        # declared in domains.yaml so this stays a framework-owned sentence
        # (the loop never imports an env module). An unparseable action is
        # defaulted by the env AND recorded as a contract violation, which is
        # what `contract_ok` then reports.
        labels = [str(a) for a in (contract.get("allowed_labels") or [])
                  if str(a).strip()]
        if labels:
            return ("The response must be exactly one action, spelled as one "
                    "of: " + " / ".join(labels) + ".")
    if domain == "polyglot":
        return ("Your written solution files are the deliverable - the response "
                "only needs a 1-3 sentence summary. Do NOT paste code or diffs.")
    if domain == "imo_proof":
        return ("The response must contain the complete proof solution text.")
    return _UNIVERSAL_RESPONSE_CONTRACT


def aborted_round_reason(report_summary: Optional[Dict[str, Any]],
                         domain_cfg: Optional[Dict[str, Any]]) -> Optional[str]:
    """Reason string when a round's ABORTED share exceeds its declaration.

    Episode domains (balrog) declare ``max_aborted_ratio`` in ``domains.yaml``.
    The evaluator already raises when EVERY episode dies; the dangerous middle
    is a PARTIAL infrastructure failure: 2/5 aborted episodes are scored 0.0, so
    the mean drops, the lineage records that lower number as a real result, and
    nothing in the pipeline ever says "this round lost episodes".

    ``None`` = no declaration, no episode facts, or within budget (the three
    no-op cases that keep every question domain byte-identical).
    """
    if not domain_cfg or not isinstance(report_summary, dict):
        return None
    declared = domain_cfg.get("max_aborted_ratio")
    if declared is None:
        return None
    try:
        limit = float(declared)
    except (TypeError, ValueError):
        raise RuntimeError(
            f"domains.yaml max_aborted_ratio is not a number: {declared!r}")
    if not 0.0 <= limit <= 1.0:
        raise RuntimeError(
            f"domains.yaml max_aborted_ratio must be within [0, 1] (got {limit})")
    ratio = report_summary.get("aborted_ratio")
    if ratio is None:
        return None
    if float(ratio) <= limit:
        return None
    aborted = report_summary.get("episodes_aborted")
    played = report_summary.get("episodes_played")
    return (f"{aborted}/{played} episode(s) aborted "
            f"({float(ratio):.0%} > limit {limit:.0%})")


def validate_action_classes(contract: Optional[Dict[str, Any]],
                            domain: Optional[str] = None) -> Dict[str, List[str]]:
    """``output_contract.action_classes`` as a validated PARTITION.

    Why this exists (docs/20 §4.1): the framework derives the action-class
    SHARES (turn / forward / interact) from a domain's own declaration instead of
    hard-coding action names, so the vocabulary stays in ``domains.yaml`` like
    ``allowed_labels`` does. The declaration is only useful if it is EXACTLY a
    partition of ``allowed_labels``: a label in two classes is double-counted, a
    label in none silently disappears from the shares, and an unknown name makes
    the reported buckets lie. All three are refused instead of reported wrong.

    Returns ``{class_name: [labels]}``; empty when the contract declares nothing
    (question domains, and every domain that has not adopted the field, stay
    byte-identical).
    """
    contract = contract or {}
    classes = contract.get("action_classes")
    if not classes:
        return {}
    where = f" (domain {domain!r})" if domain else ""
    if not isinstance(classes, dict):
        raise RuntimeError(f"domains.yaml action_classes must be a mapping{where}")
    labels = [str(a) for a in (contract.get("allowed_labels") or []) if str(a).strip()]
    if not labels:
        raise RuntimeError(
            f"domains.yaml action_classes declared without allowed_labels{where}: "
            "nothing to partition")
    owner: Dict[str, str] = {}
    normalized: Dict[str, List[str]] = {}
    for raw_name, members in classes.items():
        name = str(raw_name)
        if not isinstance(members, (list, tuple)) or not members:
            raise RuntimeError(
                f"domains.yaml action_classes.{name} must be a non-empty list{where}")
        bucket: List[str] = []
        for raw in members:
            label = str(raw)
            if not label.strip():
                raise RuntimeError(
                    f"domains.yaml action_classes.{name} carries an empty label{where}")
            if label in owner:
                raise RuntimeError(
                    f"domains.yaml action label {label!r} appears in two classes "
                    f"({owner[label]!r}, {name!r}){where}")
            owner[label] = name
            bucket.append(label)
        normalized[name] = bucket
    missing = [label for label in labels if label not in owner]
    extra = [label for label in owner if label not in labels]
    if missing or extra:
        raise RuntimeError(
            "domains.yaml action_classes must PARTITION allowed_labels"
            f"{where}: unclassified={missing or 'none'}, not-in-vocabulary={extra or 'none'}")
    return normalized


def _action_class_counts(dist: Any, classes: Dict[str, List[str]]) -> Tuple[Dict[str, int], Dict[str, int]]:
    """``({class: n}, {unclassified action: n})`` from a raw action histogram."""
    owner = {label: name for name, labels in (classes or {}).items() for label in labels}
    per = {name: 0 for name in (classes or {})}
    unclassified: Dict[str, int] = {}
    for action, n in (dist or {}).items() if isinstance(dist, dict) else []:
        try:
            count = int(n)
        except (TypeError, ValueError):
            continue
        cls = owner.get(str(action))
        if cls is None:
            unclassified[str(action)] = unclassified.get(str(action), 0) + count
        else:
            per[cls] += count
    return per, unclassified


def compute_report_summary(
    report: Optional[Dict[str, Any]],
    requested: int,
    contract: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Framework-computed objective facts injected into run_summary.

    This is measurement, not an evaluator finding.
    """
    contract = contract or {}
    requested = int(requested) if (requested and requested > 0) else None
    summary: Dict[str, Any] = {
        "sample_n_requested": requested,
        "sample_n_completed": None,
        "sample_n_evaluated": None,
        "sample_completion": None,
        "evaluated_coverage": None,
        "unevaluated_rate": None,
        "contract_ok": None,
        "label_distribution": None,
        "overall_accuracy": None,
        "random_guess_accuracy": None,
    }
    if not isinstance(report, dict):
        return summary

    # EPISODE domains (balrog): one "question" is one EPISODE, so the coverage
    # denominator the runner passed (``num_samples`` = episodes PER TASK) is the
    # wrong basis -- the real denominator is the number of PLANNED episodes
    # (tasks x per_task). The report carries both counts itself, so the summary
    # is derived from them instead (P1-9): without this every balrog generation
    # reported coverage=None, which turned `cost.truncation` / `contract.format`
    # / `policy.*` into UNKNOWN and left the evaluator with two usable checkers.
    played = report.get("episodes_played")
    planned = report.get("episodes_requested")
    if isinstance(played, (int, float)) and planned not in (None, 0):
        played = int(played)
        planned = int(planned)
        summary["episodes_requested"] = planned
        summary["episodes_played"] = played
        summary["episodes_solved"] = report.get("episodes_solved")
        summary["mean_progression"] = report.get("mean_progression")
        summary["invalid_action_rate"] = report.get("invalid_action_rate")
        summary["action_distribution"] = report.get("action_distribution")
        summary["sample_n_valid"] = played
        # The runner's ``requested`` is the PER-TASK episode count, which is not
        # a sample count in this shape: report the planned total instead so
        # requested/valid/coverage tell one consistent story.
        summary["sample_n_requested"] = planned
        if planned > 0:
            summary["coverage"] = played / planned
            summary["invalid_rate"] = 1.0 - (played / planned)
        if isinstance(summary["episodes_solved"], (int, float)) and played > 0:
            # Solve rate is the episode-domain analogue of accuracy: the fraction
            # of PLAYED episodes that reached full progression.
            summary["overall_accuracy"] = float(summary["episodes_solved"]) / played
        # Action share rides the SAME label_distribution channel the label
        # domains use, so `policy.constant-output` and `policy.accept/reject-bias`
        # work unchanged (a policy that answers "turn left" forever is a real
        # balrog defect, and until now it was invisible).
        dist = report.get("action_distribution")
        if isinstance(dist, dict) and dist:
            summary["label_distribution"] = {"prediction": dict(dist)}
        # An ABORTED episode is a PLAYED (lost) episode: it must stay in the
        # denominator, but "3 of 5 episodes died to an upstream 502" is an
        # INFRASTRUCTURE fact, not a play-quality one -- and it was invisible
        # here, so it silently depressed the generation's score (P2-16b).
        aborted = report.get("episodes_aborted")
        if isinstance(aborted, list):
            summary["episodes_aborted"] = len(aborted)
            if played > 0:
                summary["aborted_ratio"] = len(aborted) / played
        # L1 BEHAVIOUR FACTS (2026-11-11). The solved rate is the loop's only
        # improvement criterion, and on a 10-episode generation its quantum is
        # 0.1 -- measured: an IDENTICAL code+prompt+episode set scored 0.2 in
        # one run and 0.3 in another, while a prompt patch moved the turn share
        # from 80.5% to 91.4% (a real regression) with solved unchanged at 0.3.
        # These are PROCESS measurements over hundreds of steps per generation
        # (no ground truth, no answer structure), so they are safe for the
        # BLIND phase and they let the evaluator quote a stable number instead
        # of inferring "it is spinning" from an action histogram.
        behavior = report.get("behavior")
        if isinstance(behavior, dict):
            # COPY: the derived shares below are added for the evaluator, not
            # written back into the report the harness produced.
            beh = dict(behavior)
            # ACTION CLASS SHARES (docs/20 §4.1): a pure derivation from the
            # report's own histogram + the domain's declared partition. EVIDENCE
            # only -- deliberately NOT a checker input: measured, a low
            # ``interact`` share is not a defect by itself (one arm solved 5-6 of
            # 10 episodes at 7% interaction), so turning it into a threshold
            # would manufacture findings the planner cannot act on.
            #   action_class_shares        -- where the STEPS went
            #   no_progress_class_counts   -- where the WASTED steps went
            #                                 (blocked forward vs failed
            #                                 interaction: different defects)
            try:
                classes = validate_action_classes(contract)
            except RuntimeError:
                raise
            if classes:
                dist = report.get("action_distribution")
                if isinstance(dist, dict) and dist:
                    per, unclassified = _action_class_counts(dist, classes)
                    total = sum(per.values()) + sum(unclassified.values())
                    if total:
                        beh["action_class_shares"] = {
                            name: n / total for name, n in per.items()}
                    if unclassified:
                        # Fail-OPEN but loud: an action outside the declared
                        # vocabulary is drift, and it must be visible instead of
                        # silently vanishing from the shares.
                        beh["action_class_unclassified"] = unclassified
                np_counts = beh.get("no_progress_action_counts")
                if isinstance(np_counts, dict) and np_counts:
                    per_np, np_unclassified = _action_class_counts(np_counts, classes)
                    beh["no_progress_class_counts"] = per_np
                    if np_unclassified:
                        beh["no_progress_class_unclassified"] = np_unclassified
            # DEFECT-LINE CROSS-CHECK (docs/21 §3.3). The per-episode cycle line
            # (``episodes_degenerate_revisit_share``) is computed by the HARNESS
            # from a constant in ``domains/balrog/utils.py`` -- it has to be,
            # because a direct ``python -m domains.harness`` run has no framework
            # at all. The DECLARED line lives in ``domains.yaml`` and is what the
            # challenge adjudicator (and any future checker) uses, so the same
            # episode can be judged by two numbers that were each maintained
            # separately. This recomputes the aggregate from the report's own
            # per-episode rows through ``defect_lines`` and, when it disagrees
            # with the harness value, says so ONCE per generation
            # (``defect_line_drift``) instead of silently preferring one.
            #
            # ABSENT when they agree, so a run with a consistent declaration is
            # byte-identical to the pre-docs/21 report (stage-0 gate).
            try:
                declared_lines = defect_lines.declared(contract)
            except RuntimeError:
                raise
            cycle_line = None
            if declared_lines:
                cycle_line = declared_lines.get("cycle_degenerate_revisit_share")
            if cycle_line is not None:
                rows = report.get("episodes")
                if isinstance(rows, list) and rows:
                    traced = 0
                    degenerate = 0
                    for ep in rows:
                        if not isinstance(ep, dict):
                            continue
                        if ep.get("aborted"):
                            continue
                        share = ep.get("revisit_share")
                        steps = ep.get("revisit_steps")
                        if isinstance(steps, bool) or not isinstance(steps, int):
                            continue
                        traced += 1
                        if isinstance(share, (int, float)) and not isinstance(share, bool) \
                                and float(share) >= float(cycle_line):
                            degenerate += 1
                    if traced:
                        derived = degenerate / traced
                        harness = beh.get("episodes_degenerate_revisit_share")
                        if harness is None:
                            beh["episodes_degenerate_revisit_share_derived"] = derived
                        elif abs(float(harness) - derived) > 1e-9:
                            beh["defect_line_drift"] = {
                                "key": "cycle_degenerate_revisit_share",
                                "declared": float(cycle_line),
                                "harness": float(harness),
                                "derived": derived,
                                "traced_episodes": traced,
                            }
            summary["behavior"] = beh
        if contract.get("kind") == "action":
            rate = report.get("invalid_action_rate")
            # `contract_ok` = the agent actually produced a legal action on every
            # step (an unparseable one is defaulted by the env and counted in
            # ``failed_candidates``). This is the action-domain FACT behind the
            # universal `delivery.contract-violation` (docs/20 §6.19).
            summary["contract_ok"] = (None if rate is None
                                      else bool(float(rate) == 0.0))
        return summary

    summary["overall_accuracy"] = report.get("overall_accuracy")
    summary["random_guess_accuracy"] = report.get("random_guess_accuracy")
    summary["label_distribution"] = report.get("label_distribution")
    # polyglot patch-apply aggregate (counts only, no text): a sanctioned
    # extension of the run_summary projection -- the evaluator/planner must
    # SEE how many patches were repaired/rejected by the pre-flight gate,
    # otherwise a generator regression is invisible to the evolution loop
    # (the small_1028_0046 lesson: 31/90 corrupt patches went unnoticed for
    # 9 generations). Counts carry no benchmark signal; blind discipline
    # untouched. Deliberate extension -> run_tool_regression after this.
    summary["solution_patch_summary"] = report.get("solution_patch_summary")

    # Three counts, three names. Never infer one caliber from another:
    # ``questions_total`` is the denominator BEFORE grading (all submitted
    # questions), ``sample_n_completed`` counts rows that came back at all, and
    # ``sample_n_evaluated`` counts rows the harness actually graded. A report
    # that predates these explicit fields falls back to ``total`` for both
    # counts (that is the only sane reading of the legacy CSV report), but the
    # framework-owned producers always stamp all three.
    questions_total = report.get("questions_total")
    if not isinstance(questions_total, (int, float)):
        questions_total = report.get("total")
    n_completed = report.get("sample_n_completed")
    if not isinstance(n_completed, (int, float)):
        n_completed = report.get("total")
    n_evaluated = report.get("sample_n_evaluated")
    if not isinstance(n_evaluated, (int, float)):
        n_evaluated = n_completed
    if isinstance(questions_total, (int, float)):
        questions_total = int(questions_total)
    else:
        questions_total = None
    if isinstance(n_completed, (int, float)):
        n_completed = int(n_completed)
        summary["sample_n_completed"] = n_completed
        if requested:
            summary["sample_completion"] = n_completed / requested
    else:
        n_completed = None
    if isinstance(n_evaluated, (int, float)):
        n_evaluated = int(n_evaluated)
        summary["sample_n_evaluated"] = n_evaluated
        if questions_total:
            evaluated_coverage = n_evaluated / questions_total
            summary["evaluated_coverage"] = evaluated_coverage
            summary["unevaluated_rate"] = 1.0 - evaluated_coverage
    else:
        n_evaluated = None

    if contract.get("kind") == "label":
        allowed = {_normalize(a, contract) for a in (contract.get("allowed_labels") or [])}
        dist = (summary.get("label_distribution") or {}).get("prediction") or {}
        if dist:
            total_pred = sum(dist.values()) or 1
            ok = sum(v for k, v in dist.items() if _normalize(k, contract) in allowed)
            summary["contract_ok"] = bool(ok == total_pred)
        else:
            summary["contract_ok"] = None  # nothing to judge
    return summary
