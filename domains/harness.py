import os
import sys

# Add the project root to Python path
sys.path.append(os.path.join(os.path.dirname(__file__), ".."))

import argparse
import importlib
import importlib.util
import json
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from datetime import datetime
from utils.telemetry import TelemetryServer


def _audit_chain():
    """The audit hash chain, imported from the STAGED snapshot.

    A″ (docs/19 §12.65): this harness runs INSIDE the sandbox, where ``gan/``
    does not exist (``task_execution._RUNTIME_DIRS`` copies agent/ + utils/
    only), so the framework module can never be imported here. The framework
    therefore COPIES ``gan/framework/traj_chain.py`` into ``.gan_runtime/``
    (same delivery as the CM core) and this resolves it as a top-level module,
    exactly like ``domains/task_worker`` resolves ``cm``.

    Loud on failure: the chain is the tamper evidence for the task
    trajectory, and a silent fail-open would disable it without a trace.
    """
    import sys as _sys
    for cand in (os.environ.get("GAN_AUDIT_SRC") or "",
                 os.path.join(os.getcwd(), ".gan_runtime")):
        if cand and os.path.isfile(os.path.join(cand, "traj_chain.py")):
            if cand not in _sys.path:
                _sys.path.insert(0, cand)
            break
    try:
        from traj_chain import TrajChain as _Chain  # noqa: F401
        from traj_chain import stream_fingerprint as _fp  # noqa: F401
        return _Chain, _fp
    except ImportError:
        pass
    # Root/manual path (the documented `python -m domains.harness` flow, and
    # every offline test): there is no stage, but the repo IS the tree, so the
    # framework module is importable. Resolved AFTER the staged copy so a
    # sandbox never silently uses a different tree than the one it was staged
    # from.
    try:
        from gan.framework.traj_chain import TrajChain as _Chain  # noqa: F401
        from gan.framework.traj_chain import stream_fingerprint as _fp
        return _Chain, _fp
    except ImportError as exc:  # pragma: no cover -- both deliveries broken
        raise RuntimeError(
            "audit chain unavailable: neither the staged snapshot "
            "(.gan_runtime/traj_chain.py, delivered by "
            "materialize_cm_snapshot) nor gan.framework.traj_chain is "
            f"importable. A harness that cannot chain the task trajectory is "
            f"refused loudly, never run unaudited (docs/19 §12.65). ({exc})"
        ) from exc
import pandas as pd
from hydra import compose, initialize_config_dir
from utils.common import summarize_error
from utils.trajectory_log import LLM_CALLS_SIDECAR_SUFFIX


# Per-question wall budget. Default 300s; the GAN parent overrides it per
# domain via GAN_QUESTION_TIMEOUT_S (source: gan/framework/domains.yaml
# question_timeout_s, threaded by task_runner). Reasoning models spend
# 150-350s on ONE long call, so hard domains override upward.
QUESTION_TIMEOUT = int(os.environ.get("GAN_QUESTION_TIMEOUT_S", "300"))

_SANDBOXED_BALROG_MODULES = {
    "balrog_babyai": "domains.balrog.environments.babyai_text.babyai_env",
    "balrog_babaisai": "domains.balrog.environments.babaisai.babaisai_env",
}

_TASK_ENV_NAMES = {
    "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
    "PYTHONDONTWRITEBYTECODE", "PYTHONPATH",
    "GAN_TASK_DESIGN", "GAN_TASK_TOOLS_DIR", "GAN_TOOLS_LOAD_REPORT",
    "GAN_TASK_KNOWLEDGE_DIR", "GAN_TASK_BRIEF",
    # framework-owned output contract (F4/C1). MIRROR RULE: this whitelist is
    # HOP 1 of the child env chain (harness -> task_worker); a key added to
    # the framework-side whitelist (gan/framework/task_execution.py:
    # _TASK_ENV_NAMES) without being mirrored HERE (and in domains/
    # task_worker.py, hop 2) dies silently at this filter — observed live as
    # the contract never reaching the TaskAgent (field audit
    # smoke_1030_204345). Guard: scripts/local/test_task_env_mirror.py.
    "GAN_RESPONSE_CONTRACT",
    # context-management snapshot (docs/10 §11 D2/D7) + the child's seam
    # audit sidecar (§11.5: rw-bound host file, folded back by task_runner)
    "GAN_CM_CORE", "GAN_CM_POLICY", "GAN_CM_ASSEMBLY",
                      "GAN_CM_EVENTS",
    # CM-03 generation latch (docs/19 §12.16): HARNESS-ORIGINATED, never
    # parent-supplied — this process sets them after a question's seam
    # events showed a named-assembly or named-policy failure (the snapshot
    # is fixed for the whole generation, so re-attempting per question
    # cannot change the outcome). Listed so the hop-1 audit face shows
    # everything that crosses it.
    "GAN_CM_ASSEMBLY_DISABLED", "GAN_CM_POLICY_DISABLED",
    # timeout plumbing (consumers: QUESTION_TIMEOUT above, agent/llm.py
    # per-call client budget). The thinking-intensity knob does NOT ride the
    # env: it is threaded explicitly (CLI --reasoning_effort -> payload).
    "GAN_QUESTION_TIMEOUT_S", "GAN_LLM_TIMEOUT_S",
    "GAN_SECURE_CAPABILITY_HOLDER",
    "GAN_SECURE_MODE", "PYTHON_DOTENV_DISABLED",
}
_SANDBOX_ETC_MARKER = "/etc/.rsi-gan-sandbox"
_SANDBOX_ETC_MARKER_CONTENT = b"RSI_GAN_SANDBOX_ETC_V1\n"
_SANDBOX_HOSTNAME = "rsi-gan-sandbox"
_SANDBOX_ETC_REQUIRED_FILES = {
    ".rsi-gan-sandbox",
    "group",
    "hostname",
    "hosts",
    "localtime",
    "nsswitch.conf",
    "passwd",
    "timezone",
}
_SANDBOX_ETC_OPTIONAL_FILES = {
    "ld.so.cache",
    "ssl/openssl.cnf",
    "ssl/certs/ca-certificates.crt",
}
_SANDBOX_ETC_ALLOWED_DIRS = {"ssl", "ssl/certs"}
# Projections the root-side builder (gan.framework.sandbox_etc) gained after
# this mirror existed (smoke_1030_195145 field audit, docs/17 §13): the
# OpenJDK security subtree (dereferenced real files under java-N-openjdk/) and
# the Debian alternatives registry (re-created symlinks under alternatives/).
# The sandbox carries no gan/, so these MUST be mirrored here in lockstep —
# a builder-side projection without a mirror update fails every nested
# sandbox preflight ("unsafe directory: alternatives").
_SANDBOX_ETC_JAVA_RE = re.compile(r"java-\d+-openjdk(/.*)?$")
_SANDBOX_ETC_ALT_RE = re.compile(r"alternatives(/.*)?$")


def _etc_mount_is_read_only(device):
    expected_device = f"{os.major(device)}:{os.minor(device)}"
    with open("/proc/self/mountinfo", "r", encoding="ascii") as handle:
        for line in handle:
            fields = line.split()
            if (len(fields) >= 6 and fields[2] == expected_device
                    and fields[4] == "/etc"
                    and "ro" in fields[5].split(",")):
                return True
    return False


def _audit_projected_etc_tree(root: str, root_uid: int) -> None:
    """Fail-closed walk audit of one projected /etc tree.

    Child-side mirror of ``gan.framework.sandbox_etc.validate_sandbox_etc``:
    the sandbox carries no ``gan/`` (docs/10 §11.0.1), so the allowlist is
    necessarily duplicated here. ANY new builder-side projection must extend
    BOTH copies — ``scripts/local/test_sandbox_etc_mirror.py`` builds a real
    projection and runs this audit as the drift guard (it would have caught
    both the JDK and the alternatives drift of smoke_1030_195145).
    """
    observed_files = set()
    for current, directories, files in os.walk(root, followlinks=False):
        relative_root = os.path.relpath(current, root)
        relative_root = "" if relative_root == "." else relative_root
        for name in directories:
            relative = "/".join(part for part in (relative_root, name) if part)
            info = os.lstat(os.path.join(current, name))
            allowed_dir = (relative in _SANDBOX_ETC_ALLOWED_DIRS
                           or bool(_SANDBOX_ETC_JAVA_RE.match(relative))
                           or bool(_SANDBOX_ETC_ALT_RE.match(relative)))
            if (not allowed_dir
                    or not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != root_uid
                    or stat.S_IMODE(info.st_mode) != 0o555):
                raise RuntimeError(
                    f"TaskAgent sandbox /etc contains an unsafe directory: {relative}"
                )
        for name in files:
            relative = "/".join(part for part in (relative_root, name) if part)
            info = os.lstat(os.path.join(current, name))
            if _SANDBOX_ETC_ALT_RE.match(relative):
                # alternatives entries are re-created SYMLINKS (their targets
                # live in the sandbox's read-only /usr view); a regular file
                # here means the projection was tampered with
                if (not stat.S_ISLNK(info.st_mode)
                        or info.st_uid != root_uid
                        or info.st_nlink != 1):
                    raise RuntimeError(
                        "TaskAgent sandbox /etc contains an unsafe "
                        f"alternatives entry: {relative}"
                    )
            elif (relative not in (_SANDBOX_ETC_REQUIRED_FILES
                                   | _SANDBOX_ETC_OPTIONAL_FILES)
                  and not _SANDBOX_ETC_JAVA_RE.match(relative)):
                raise RuntimeError(
                    f"TaskAgent sandbox /etc contains an unsafe file: {relative}"
                )
            elif (not stat.S_ISREG(info.st_mode)
                  or info.st_uid != root_uid
                  or stat.S_IMODE(info.st_mode) != 0o444
                  or info.st_nlink != 1):
                raise RuntimeError(
                    f"TaskAgent sandbox /etc contains an unsafe file: {relative}"
                )
            observed_files.add(relative)
    if not _SANDBOX_ETC_REQUIRED_FILES <= observed_files:
        raise RuntimeError("TaskAgent sandbox /etc projection is incomplete")


def _require_projected_etc():
    """Refuse nested sandboxing unless the parent supplied the trusted /etc."""
    root_info = os.lstat("/etc")
    if (not stat.S_ISDIR(root_info.st_mode)
            or stat.S_IMODE(root_info.st_mode) != 0o555
            or not _etc_mount_is_read_only(root_info.st_dev)):
        raise RuntimeError("TaskAgent sandbox requires the sanitized /etc projection")
    _audit_projected_etc_tree("/etc", root_info.st_uid)

    fd = os.open(_SANDBOX_ETC_MARKER,
                 os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        content = os.read(fd, len(_SANDBOX_ETC_MARKER_CONTENT) + 1)
    finally:
        os.close(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != root_info.st_uid
            or stat.S_IMODE(info.st_mode) != 0o444 or info.st_nlink != 1
            or content != _SANDBOX_ETC_MARKER_CONTENT):
        raise RuntimeError("TaskAgent sandbox /etc projection marker is invalid")

def _task_child_env(base_env):
    """Return a non-secret allowlist for the trusted worker and agent child."""
    return {key: value for key, value in base_env.items()
            if key in _TASK_ENV_NAMES or key.startswith("LC_")}


def _design_cost_overrides():
    """Reserved task cost keys -> per-question overrides (docs/10 §10, phase C).

    Reads the framework-persisted design snapshot (``GAN_TASK_DESIGN``). That
    file was already CLAMPED parent-side (``DomainTaskRunner`` ->
    ``cost_keys.clamp_cost_config``) before persist, so this extraction is a
    defensive type-guarded pass-through, NOT a second clamp authority. Legacy
    direct runs (no design file) return None and behave exactly as before.
    """
    path = os.environ.get("GAN_TASK_DESIGN")
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        return None
    cost = cfg.get("cost") if isinstance(cfg, dict) else None
    if not isinstance(cost, dict):
        return None
    # STDLIB-ONLY import (agent/llm_params): agent.llm would pull litellm whose
    # import-time load_dotenv crashes under the restricted sandbox uid.
    from agent.llm_params import REASONING_EFFORTS
    out = {}
    v = cost.get("per_question_max_tool_calls")
    if type(v) is int and v > 0:
        out["max_tool_calls"] = v
    v = cost.get("per_question_token_budget")
    if type(v) is int and v > 0:
        out["token_budget"] = v
    # The effort DESIGN KEY overrides the CLI/models value for this child
    # (docs/10 §10.0.2); the model itself stays models.yaml-owned.
    v = cost.get("reasoning_effort")
    if isinstance(v, str) and v in REASONING_EFFORTS:
        out["reasoning_effort"] = v
    return out or None


def _accepted_kwargs(cls, kwargs):
    """Filter kwargs to what ``cls.__init__`` accepts (legacy custom TaskAgents)."""
    if not kwargs:
        return {}
    import inspect
    try:
        params = inspect.signature(cls.__init__).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    return {k: v for k, v in kwargs.items() if k in params}


class _SandboxedBalrogAgent:
    def __init__(self, model, chat_history_file, proxy_socket, proxy_token,
                 reasoning_effort=None, cost_overrides=None,
                 cm_events_target=None):
        self.model = model
        self.chat_history_file = chat_history_file
        self.proxy_socket = proxy_socket
        self.proxy_token = proxy_token
        self.reasoning_effort = reasoning_effort
        self.cost_overrides = cost_overrides
        # Host path of the ONE CM seam sidecar for this harness run. Question
        # domains get theirs from ``run_agent`` (next to ``agent_evals``); the
        # balrog path has no ``run_agent`` per episode of its own, so the
        # harness hands it down through the factory. ``None`` keeps the legacy
        # "no sidecar" behaviour of direct/legacy balrog runs.
        self.cm_events_target = cm_events_target

    def forward(self, inputs):
        prediction = _run_sandboxed_agent(
            self.model,
            inputs,
            "./task_agent.py",
            self.chat_history_file,
            self.proxy_socket,
            self.proxy_token,
            self.reasoning_effort,
            self.cost_overrides,
            # ONE STEP of one multi-step episode: the episode transcript is
            # appended by the parent-side telemetry sink, so this child's
            # construction-time reset must NOT truncate the earlier steps
            # (docs/19 §12.28 F5 P1 + balrog P2-18b).
            trajectory_reset=False,
            cm_events_target=self.cm_events_target,
        )
        return prediction, []


class _SandboxedBalrogAgentFactory:
    def __init__(self, model, proxy_socket, proxy_token, reasoning_effort=None):
        if not proxy_socket or not proxy_token:
            raise RuntimeError("GAN Balrog evaluation requires a scoped task proxy")
        if not shutil.which("bwrap"):
            raise RuntimeError(
                "GAN Balrog evaluation requires bwrap; refusing an unsandboxed run"
            )
        proxy_socket = os.path.realpath(proxy_socket)
        if (not os.path.exists(proxy_socket)
                or not stat.S_ISSOCK(os.stat(proxy_socket).st_mode)):
            raise RuntimeError("GAN Balrog task proxy socket is missing or invalid")
        self.model = model
        self.proxy_socket = proxy_socket
        self.proxy_token = proxy_token
        self.reasoning_effort = reasoning_effort
        self.cost_overrides = _design_cost_overrides()
        self.cm_events_target = None

    def set_cm_events_target(self, path):
        """Declare the run's CM seam sidecar (called by ``harness_balrog``).

        A SETTER rather than a constructor argument on purpose: the factory has
        to exist before ``harness_balrog`` runs, and only ``harness_balrog``
        knows the FINAL output directory (``eval.resume_from`` or
        ``eval.output_dir/<run_id>``). Routing the path through one setter keeps
        that rule single-sourced in the balrog harness, so it cannot drift from
        ``gan.framework.paths.task_cm_events_path`` -- the path ``task_runner``
        ingests. Without it every balrog generation reported
        ``cm_events_ingest_empty`` ("sidecar file missing") while the seam
        events only ever existed in the harness's own
        ``[f5] ... cm_events=N`` print.
        """
        self.cm_events_target = path or None

    def create_agent(self, chat_history_file):
        return _SandboxedBalrogAgent(
            self.model,
            chat_history_file,
            self.proxy_socket,
            self.proxy_token,
            self.reasoning_effort,
            self.cost_overrides,
            self.cm_events_target,
        )


def _require_sandboxed_balrog_runtime(domain):
    try:
        importlib.import_module(_SANDBOXED_BALROG_MODULES[domain])
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            f"{domain} dependency is missing: {exc.name or exc}"
        ) from exc


def get_dataset(domain, subset="", dataset_root=None):
    # Only the parent harness receives this path. It is never placed in the
    # environment or payload of the sandboxed TaskAgent worker.
    root = os.path.abspath(dataset_root) if dataset_root else os.getcwd()
    if "imo_" in domain:
        rel = f"domains/imo/{domain.split('_')[-1]}bench{subset}.csv"
    elif domain in ["search_arena", "paper_review"]:
        rel = f"domains/{domain}/dataset{subset}.csv"
    else:
        return None
    path = os.path.join(root, rel)
    return pd.read_csv(path, dtype=str)


def _sandbox_path(run_root, host_path):
    run_root = os.path.realpath(run_root)
    host_path = os.path.realpath(host_path)
    try:
        contained = os.path.commonpath([run_root, host_path]) == run_root
    except ValueError:
        contained = False
    if not contained:
        raise ValueError(f"TaskAgent path must stay below the run directory: {host_path}")
    return "/workspace/" + os.path.relpath(host_path, run_root).replace(os.sep, "/")


def _add_empty_parents(command, path, created):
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


def _telemetry_stream_target(msg, trajectory_source):
    """Host file a telemetry message belongs to (transcript vs llm_calls).

    The task child owns TWO audit streams and they have different audiences:
    the transcript is the agent's EVIDENCE (rendered to the roles) and the
    ``.llm_calls.jsonl`` sidecar is per-call ACCOUNTING. Untagged forwarding
    flattened both into the transcript -- audit rows on the evidence surface,
    and no host sidecar at all (every episode reported ``llm_calls: null``).
    """
    if (msg or {}).get("stream") == "llm_calls":
        return trajectory_source + LLM_CALLS_SIDECAR_SUFFIX
    return trajectory_source


def _telemetry_reset_allowed(msg, trajectory_reset):
    """May this telemetry message TRUNCATE its target stream?

    ``trajectory_reset=False`` marks a child that is ONE STEP of a multi-step
    episode (balrog): its construction-time ``trajectory_log.reset()`` must not
    wipe the rows the earlier steps of the same episode already delivered.
    The decision lives on the parent (trusted) side of the sink, so a child
    that changed its own logging behaviour cannot re-enable the truncation.
    """
    if (msg or {}).get("type") != "traj_reset":
        return False
    if (msg or {}).get("stream") == "llm_calls":
        return True
    return bool(trajectory_reset)


def _sandbox_command(run_root, agent_path, proxy_socket=None,
                     telemetry_socket=None):
    """Create a fail-closed Bubblewrap command for one TaskAgent question."""
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise RuntimeError(
            "TaskAgent sandbox is required, but 'bwrap' is not installed. "
            "Refusing to run TaskAgent without benchmark isolation."
        )
    _require_projected_etc()

    agent_host = os.path.normpath(os.path.join(run_root, agent_path))
    _sandbox_path(run_root, agent_host)  # validates containment

    required_binds = (
        ("TaskAgent file", agent_host, os.path.isfile, "file"),
        ("agent directory", os.path.join(run_root, "agent"), os.path.isdir, "directory"),
        ("utils directory", os.path.join(run_root, "utils"), os.path.isdir, "directory"),
        (
            "domains/__init__.py",
            os.path.join(run_root, "domains", "__init__.py"),
            os.path.isfile,
            "file",
        ),
        (
            "domains/task_worker.py",
            os.path.join(run_root, "domains", "task_worker.py"),
            os.path.isfile,
            "file",
        ),
    )
    for label, source, predicate, expected_type in required_binds:
        if not predicate(source):
            raise RuntimeError(
                f"Sandbox bind source for {label} is missing or not a {expected_type}: {source}"
            )
    if proxy_socket:
        proxy_socket = os.path.realpath(proxy_socket)
        if not os.path.exists(proxy_socket) or not stat.S_ISSOCK(os.stat(proxy_socket).st_mode):
            raise RuntimeError(f"Task proxy socket is missing or not a socket: {proxy_socket}")

    command = [
        bwrap,
        "--die-with-parent",
        "--new-session",
        "--unshare-all",
        "--unshare-net",
        "--cap-drop", "ALL",
        "--hostname", _SANDBOX_HOSTNAME,
    ]

    # System runtime is read-only. No repository/data parent is mounted.
    created = {"/"}
    for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64"):
        if os.path.exists(path):
            command.extend(["--ro-bind", path, path])
            created.add(path)
    command.extend(["--ro-bind", "/etc", "/etc"])
    created.add("/etc")

    # Support an interpreter installed in a venv/conda prefix outside /usr
    # without exposing its parent directories.
    python_prefix = os.path.realpath(sys.prefix)
    if not any(
        python_prefix == root or python_prefix.startswith(root + os.sep)
        for root in ("/usr", "/bin", "/sbin", "/lib", "/lib64")
    ):
        _add_empty_parents(command, python_prefix, created)
        command.extend(["--ro-bind", python_prefix, python_prefix])
        created.add(python_prefix)

    command.extend([
        "--proc", "/proc",
        "--dev", "/dev",
        "--tmpfs", "/tmp",
        "--dir", "/workspace",
        "--dir", "/workspace/domains",
        "--ro-bind", agent_host, "/workspace/task_agent.py",
        "--ro-bind", os.path.join(run_root, "agent"), "/workspace/agent",
        "--ro-bind", os.path.join(run_root, "utils"), "/workspace/utils",
        "--ro-bind", os.path.join(run_root, "domains", "__init__.py"),
        "/workspace/domains/__init__.py",
        "--ro-bind", os.path.join(run_root, "domains", "task_worker.py"),
        "/workspace/domains/task_worker.py",
    ])
    if proxy_socket:
        command.extend(["--ro-bind", proxy_socket, "/workspace/.llm.sock"])
    # .gan_runtime only exists inside a GAN run copy (assembled by
    # gan.framework.task_execution). Legacy direct-harness sandbox runs do not
    # set GAN_TASK_DESIGN, so binding it must be conditional, not fatal.
    runtime_dir = os.path.join(run_root, ".gan_runtime")
    if os.path.isdir(runtime_dir):
        command.extend([
            "--ro-bind", runtime_dir,
            "/workspace/.gan_runtime",
        ])
    # NOTE: no gan/ ro-bind. The one framework-dependent component imports its
    # frozen write primitive from the base layer (agent.sandbox_write), and
    # agent/ is bound unconditionally for every domain. The context-management
    # snapshot lives under .gan_runtime/cm (GAN_CM_CORE) — delivered by the
    # same ro-bind above, still no gan/ (docs/10 §11.0.1).
    # Task-child CM audit sidecar (docs/10 §11.5): a rw BIND, because the
    # tmpfs /workspace dies with the sandbox and the parent ingests the events
    # after the child exits.
    #
    # The bind source MUST be a file this process owns: the sandbox root here
    # is the STAGE copy (``stage_root``), while the ingested sidecar lives in
    # the run dir — and the run dir itself is bound READ-ONLY into the
    # sandbox. Binding the run-dir file was the CM-02 bug: the source did not
    # exist under ``stage_root``, the bind was skipped, and the child silently
    # created /workspace/cm_events.jsonl inside the tmpfs — every append
    # "succeeded" and the ingested sidecar stayed empty. Staging the file and
    # copying it back is the same contract the trajectory already uses.
    # F5 P1 (docs/19 §12.28): NO trajectory/sidecar bind — the child holds
    # NO write authority over its audit streams; rows arrive over the
    # telemetry socket and the harness writes them (hash-chained). The
    # socket is ro-bound like the LLM proxy socket (connect needs file-perm,
    # not a writable mount).
    if telemetry_socket:
        command.extend([
            "--ro-bind", telemetry_socket, "/workspace/.telemetry.sock",
            "--setenv", "GAN_TELEMETRY_UNIX", "/workspace/.telemetry.sock",
        ])
    command.extend([
        "--tmpfs", "/workspace/scratch",
        "--chdir", "/workspace/scratch",
        "--setenv", "HOME", "/tmp",
        "--setenv", "TMPDIR", "/tmp",
        "--setenv", "PWD", "/workspace/scratch",
        "--setenv", "PYTHONPATH", "/workspace",
        "--setenv", "GAN_SECURE_CAPABILITY_HOLDER", "1",
        "--setenv", "GAN_SECURE_MODE", "1",
        "--setenv", "PYTHON_DOTENV_DISABLED", "1",
        sys.executable,
        "-m", "domains.task_worker",
    ])
    return command


# CM-03 generation latch (docs/19 §12.16): set when ANY question of this
# harness process produced a ``cm_assembly_failed`` / ``cm_policy_failed``
# seam event. The CM snapshot is fixed for the whole generation (module bytes
# cannot change), so later questions in the same generation must not
# re-attempt the named module — each attempt would burn the exec budget and
# leak a worker thread for an outcome that cannot differ. The flags cross to
# the agent child as ``GAN_CM_*_DISABLED=1``; the child honors them at
# session build (``task_worker._build_cm_session``).
#
# A MUTABLE HOLDER on purpose (docs/19 §12.54-A). Both flags are written from
# ``_run_sandboxed_agent``, and a module-level REBINDING there needs one
# ``global`` declaration per name: the missing one turned the read below into
# ``UnboundLocalError`` on EVERY task question, the per-question isolation
# swallowed it into a blank prediction, and the whole generation failed
# silently while reading as a bad agent. Items of a dict cannot hit that class
# at all — no name is ever rebound, so no declaration can be forgotten.
_CM_LATCH = {"assembly": False, "policy": False}

# The CM seam sidecar is ONE file per harness run, but a balrog run puts
# several EPISODE WORKERS in parallel (``harness_episode_workers``) and each of
# them owns its own telemetry thread. The append therefore has to be serialized
# here: two workers interleaving a partial line would make
# ``task_runner._ingest_cm_events`` read back a torn JSON line (it skips those),
# i.e. lose audit events silently. Question domains are sequential, so the lock
# is uncontended there.
_CM_SIDECAR_LOCK = threading.Lock()

# kind -> the child env key that carries it (task_worker whitelists both).
_CM_LATCH_ENV = {
    "assembly": "GAN_CM_ASSEMBLY_DISABLED",
    "policy": "GAN_CM_POLICY_DISABLED",
}


def _apply_cm_latches(env, latch=None):
    """Project the generation latch onto one child env (docs/19 §12.16 C3).

    ONE place owns the latch->env mapping, so the two kinds can never drift
    apart and a regression test can assert the contract without spawning a
    sandbox. Only ``True`` writes the flag: the child compares ``=="1"``, so a
    cleared latch must write NOTHING rather than a ``"0"`` that would read as
    set. Mutates and returns ``env`` (the caller owns the dict)."""
    latch = _CM_LATCH if latch is None else latch
    for kind, key in _CM_LATCH_ENV.items():
        if latch.get(kind):
            env[key] = "1"
    return env


def _cm_latch_scan(staged_lines: str) -> bool:
    """True when staged seam-event lines show a named-assembly failure.

    The trigger matches the p/e latch (``assembly_failures > 0``): only
    strike-counted failures latch. EVERY ``cm_assembly_failed`` is
    strike-counted, the LOAD phase included — ``_note_assembly_failure(
    phase="load")`` counts it and emits the same event (docs/19
    §12.17/§12.30: load-once caches the module failure, so a reload of
    byte-identical module code would just fail again; the one-strike latch
    is the intended semantics). The presence of the event alone is
    therefore the trigger, exactly like the policy scan below."""
    return '"cm_assembly_failed"' in (staged_lines or "")


def _cm_policy_latch_scan(staged_lines: str) -> bool:
    """True when staged seam-event lines show a named-policy failure.

    Mirror of ``_cm_latch_scan`` (docs/19 §12.30 rule 3 — the persistence
    layer is kind-symmetric): every ``cm_policy_failed`` is strike-counted
    (``_note_policy_failure``), so the presence of the event alone is the
    trigger — same one-event-per-strike contract as the assembly scan."""
    return '"cm_policy_failed"' in (staged_lines or "")


def _run_sandboxed_agent(model, inputs, agent_path, trajectory_path, proxy_socket=None, proxy_token=None,
                         reasoning_effort=None, cost_overrides=None,
                         cm_events_target=None, trajectory_reset=True):
    # ``trajectory_reset=False`` marks a child that is ONE STEP of a
    # multi-step episode (balrog): its construction-time
    # ``trajectory_log.reset()`` must NOT truncate the host transcript that the
    # earlier steps of the SAME episode already filled. The suppression lives
    # on the parent (trusted) side of the telemetry sink, so a child that
    # changed its own logging behaviour cannot re-enable the truncation.
    # (No ``global`` needed: the generation latch lives in the ``_CM_LATCH``
    # holder, so this function never REBINDS a module-level name -- the class
    # of bug that killed every task question once docs/19 §12.54-A.)
    # Private run ancestors deliberately remain non-traversable to the
    # sandbox uid. Bubblewrap also cannot reliably open bind sources through
    # /proc/self/fd, so stage only the allowlisted inputs in a private /tmp
    # directory owned by this uid and bind from there.
    trajectory_path = os.path.abspath(trajectory_path)
    os.makedirs(os.path.dirname(trajectory_path), exist_ok=True)
    # A file bind must exist before Bubblewrap constructs the namespace. The
    # trajectory may live outside run_root when resuming from an external
    # output directory; only this single file is exposed to the sandbox.
    with open(trajectory_path, "a", encoding="utf-8"):
        pass

    if proxy_socket and not proxy_token:
        raise RuntimeError("Task sandbox proxy socket requires a scoped token")
    payload = {
        "model": model,
        "inputs": inputs,
        "agent_path": "/workspace/task_agent.py",
        "trajectory_path": "/workspace/trajectory.jsonl",
        "proxy_socket": "/workspace/.llm.sock" if proxy_socket else None,
        "proxy_token": proxy_token,
        # Thinking-intensity knob rides the stdin PAYLOAD (explicit CLI arg ->
        # payload -> TaskAgent), never the environment.
        "reasoning_effort": reasoning_effort,
    }
    # Reserved cost keys (docs/10 §10): per-question budget fields ride the
    # same explicit payload chain as reasoning_effort (B21 -- never the env).
    if cost_overrides:
        if cost_overrides.get("max_tool_calls") is not None:
            payload["max_tool_calls"] = int(cost_overrides["max_tool_calls"])
        if cost_overrides.get("token_budget") is not None:
            payload["token_budget"] = int(cost_overrides["token_budget"])
    child_env = _task_child_env(os.environ)
    # CM-03 generation latch: an earlier question of THIS generation failed
    # its named assembly / policy — later questions get the latch flag (the
    # child keeps the design claim but never loads the module; every cm_view
    # then reads <kind>_disabled=true, so the latch is loud, not silent).
    _apply_cm_latches(child_env)

    # The result channel is an anonymous temporary file. Only the trusted
    # task_worker receives its fd; the TaskAgent child is spawned later with
    # close_fds=True and a different, worker-local result fd.
    run_fd = os.open(".", os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    run_root = f"/proc/self/fd/{run_fd}"
    stage_root = tempfile.mkdtemp(prefix="rsi-gan-task-", dir="/tmp")
    # F5 P1: initialized before the try so an early-staging failure cannot
    # make the finally block NameError on the teardown path.
    _telemetry = None
    cm_received: list = []
    try:
        run_real = os.path.realpath(run_root)
        trajectory_real = os.path.realpath(trajectory_path)
        try:
            in_run = os.path.commonpath([run_real, trajectory_real]) == run_real
        except ValueError:
            in_run = False
        trajectory_source = (
            os.path.join(run_root, os.path.relpath(trajectory_real, run_real))
            if in_run else trajectory_path
        )

        # Copy only the files needed by the task worker. The source paths use
        # the inherited directory fd, while bwrap sees ordinary /tmp paths.
        agent_source = (
            agent_path if os.path.isabs(agent_path)
            else os.path.join(run_root, agent_path)
        )
        _sandbox_path(run_root, agent_source)
        if not os.path.isfile(agent_source):
            raise RuntimeError(
                f"Sandboxed TaskAgent file is missing: {agent_source}"
            )
        shutil.copy2(agent_source, os.path.join(stage_root, "task_agent.py"))
        for name in ("agent", "utils"):
            shutil.copytree(os.path.join(run_root, name),
                            os.path.join(stage_root, name), symlinks=False)
        os.makedirs(os.path.join(stage_root, "domains"), exist_ok=True)
        for name in ("__init__.py", "task_worker.py"):
            shutil.copy2(os.path.join(run_root, "domains", name),
                         os.path.join(stage_root, "domains", name))
        runtime_source = os.path.join(run_root, ".gan_runtime")
        if os.path.isdir(runtime_source):
            shutil.copytree(runtime_source,
                            os.path.join(stage_root, ".gan_runtime"),
                            symlinks=False)
        # F5 P1 (docs/19 §12.28): the telemetry channel REPLACES the staged
        # trajectory/sidecar copy-back contract. The harness (trusted) owns
        # both streams now: trajectory rows are hash-chained INTO the real
        # host file; cm events append straight to the host sidecar that
        # task_runner ingests. Pre-create the sidecar so a zero-event run
        # reads as "present but empty", not "missing".
        if cm_events_target:
            host_cm_events = os.path.abspath(cm_events_target)
            os.makedirs(os.path.dirname(host_cm_events), exist_ok=True)
            with open(host_cm_events, "a", encoding="utf-8"):
                pass
        _Chain, _fp = _audit_chain()
        chain = _Chain()
        cm_received: list = []
        telemetry_socket = os.path.join(stage_root, "telemetry.sock")

        def _on_telemetry(msg):
            mtype = msg.get("type")
            # STREAM ROUTING (balrog P2-18 / A1): the child owns TWO audit
            # streams -- its transcript and the per-call ``.llm_calls.jsonl``
            # sidecar -- and flattening both into the transcript put the
            # per-call rows on the EVIDENCE surface while the host sidecar was
            # never created (every episode then reported ``llm_calls: null``).
            # The stream tag keeps them apart; the chain is keyed by base path,
            # so each stream keeps its own head (traj_chain docstring).
            target = _telemetry_stream_target(msg, trajectory_source)
            if mtype == "traj_row" and isinstance(msg.get("record"), dict):
                from utils import trajectory_log as _tlog
                _tlog.append(target, chain.stamp(target, msg["record"]))
            elif mtype == "traj_reset":
                if not _telemetry_reset_allowed(msg, trajectory_reset):
                    # A multi-step episode keeps appending: dropping the reset
                    # is what preserves every earlier step in the archive.
                    return
                from utils import trajectory_log as _tlog
                _tlog.reset(target)
            elif mtype == "cm_event" and isinstance(msg.get("event"), dict):
                cm_received.append(msg["event"])
                if cm_events_target:
                    line = json.dumps(msg["event"], ensure_ascii=False,
                                      default=str) + "\n"
                    # Serialized for the parallel-episode case; see
                    # ``_CM_SIDECAR_LOCK``.
                    with _CM_SIDECAR_LOCK:
                        with open(os.path.abspath(cm_events_target), "a",
                                  encoding="utf-8") as handle:
                            handle.write(line)

        _telemetry = TelemetryServer(telemetry_socket, _on_telemetry)
        _telemetry.start()

        with tempfile.TemporaryFile(mode="w+b") as result_file:
            result_fd = result_file.fileno()
            payload["result_fd"] = result_fd
            # S (docs/19 §12.61): a QUESTION TIMEOUT must not skip the latch
            # feed. `subprocess.run(timeout=...)` used to raise straight past
            # the scan, so a generation whose first question timed out after
            # the module had already failed never latched it — every later
            # question paid the same failure again (the latch's whole point is
            # "one strike, rest of the generation"). The scan therefore runs
            # on EVERY exit path, including the timeout one.
            _run_timeout: Optional[BaseException] = None
            proc = None
            try:
                proc = subprocess.run(
                    _sandbox_command(stage_root, "./task_agent.py",
                                     proxy_socket,
                                     telemetry_socket=telemetry_socket),
                    input=json.dumps(payload, ensure_ascii=False, default=str),
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    env=child_env,
                    timeout=QUESTION_TIMEOUT,
                    pass_fds=(result_fd,),
                )
            except subprocess.TimeoutExpired as exc:
                _run_timeout = exc
            # F5 P1: no copy-back — the sink appended received cm events to
            # the host sidecar LIVE (the writer is the trusted harness now).
            # The CM-03 generation latch feed reads the RECEIVED events
            # (joined back to lines — the scan's contract is text).
            _latch_text = "".join(
                json.dumps(e, ensure_ascii=False, default=str) + "\n"
                for e in cm_received)
            # CM-03 generation latch feed: ONE kind-symmetric loop (docs/19
            # §12.30 rule 3 promises symmetry; two hand-copied blocks are
            # exactly how the policy half was broken once).
            for kind, scan in (("assembly", _cm_latch_scan),
                               ("policy", _cm_policy_latch_scan)):
                if scan(_latch_text) and not _CM_LATCH[kind]:
                    _CM_LATCH[kind] = True
                    print(f"[cm] {kind} latched for the rest of this "
                          f"generation (cm_{kind}_failed seen)", flush=True)
            if _run_timeout is not None:
                # the latch feed has run; keep the pre-S contract (the caller
                # maps TimeoutExpired to its own per-question failure)
                raise _run_timeout
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "no worker output")[-2000:]
                raise RuntimeError(f"Sandboxed TaskAgent failed (rc={proc.returncode}): {detail}")

            # A LIVE socket that delivered NOTHING is the exact shape of a dead
            # audit channel — the socket path dropped at an env hop, a refused
            # connect, a client that could not be imported, or an agent that
            # never logs. It used to be silent whenever rc == 0: the child's own
            # diagnostic ("[f5] telemetry channel not established / up") lives
            # in a PIPE the harness throws away on success, and the finally-line
            # below only speaks when the chain is non-empty. Measured cost of
            # that silence: docs/19 §12.66 — every generation's trajectory
            # archive came back empty and its CORRECT answer was nulled to
            # score=null while nothing in the run said why.
            if _telemetry is not None and _telemetry.rows == 0:
                _child_diag = "\n".join(
                    part for part in ((proc.stdout or "").strip(),
                                      (proc.stderr or "").strip()) if part)
                print("[WARN] f5 audit channel delivered 0 trajectory rows and "
                      f"{_telemetry.cm_events} cm events for this question "
                      f"(connected={_telemetry.connected}, "
                      f"socket={telemetry_socket}) — the task trajectory will be "
                      "empty, so the generation's archive will FAIL and its score "
                      "will be nulled"
                      + (f"\n[WARN] child diagnostics:\n{_child_diag[-1200:]}"
                         if _child_diag else ""), flush=True)

            result_file.seek(0)
            raw_result = result_file.read()
            # F5 P1: no trajectory copy-back — the telemetry sink wrote the
            # real host file live (hash-chained).
    finally:
        if _telemetry is not None:
            _telemetry.stop()
        _, _fp = _audit_chain()
        fseq, fhead, freason = _fp(trajectory_source)
        if fseq > 0 or freason:
            print(f"[f5] traj rows chained={fseq} head={fhead} "
                  f"reason={freason} cm_events={len(cm_received)}", flush=True)
        shutil.rmtree(stage_root, ignore_errors=True)
        os.close(run_fd)

    if not raw_result:
        raise RuntimeError("Trusted TaskAgent worker returned no result")
    try:
        result = json.loads(raw_result.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Trusted TaskAgent worker returned invalid result JSON") from exc
    if not isinstance(result, dict) or set(result) != {"prediction"}:
        raise RuntimeError("Trusted TaskAgent worker returned an invalid result object")
    return result["prediction"]


def run_agent(TaskAgent, model, row, evals_folder, format_input_dict,
              question_id_col, sandbox_task_agent=False, agent_path="./task_agent.py",
              proxy_socket=None, proxy_token=None, reasoning_effort=None,
              cost_overrides=None):
    question_id = row[question_id_col]
    chat_history_path = os.path.join(evals_folder, f"chat_history_{question_id}.jsonl")
    inputs = format_input_dict(row)
    _t0 = time.time()
    if sandbox_task_agent:
        prediction = _run_sandboxed_agent(
            model, inputs, agent_path, chat_history_path,
            proxy_socket, proxy_token,
            reasoning_effort=reasoning_effort,
            cost_overrides=cost_overrides,
            # The OUTPUT tree (parent of agent_evals) is the only tree that
            # is read-write INSIDE the sandbox namespace, so the seam sidecar
            # is folded back there, never next to the run-dir inputs.
            cm_events_target=os.path.join(os.path.dirname(evals_folder),
                                          "cm_events.jsonl"))
        print(f"[timing] question {question_id}: {time.time() - _t0:.1f}s "
              f"(budget {QUESTION_TIMEOUT}s, {'blank' if not str(prediction).strip() else 'prediction produced'})",
              flush=True)
        return prediction
    # In-process (legacy direct runs): pass the budget fields only when the
    # loaded TaskAgent actually accepts them (cost_overrides is None for every
    # legacy direct run, so this is a no-op there).
    extra = _accepted_kwargs(TaskAgent, {
        k: cost_overrides[k] for k in ("max_tool_calls", "token_budget")
        if cost_overrides and cost_overrides.get(k) is not None})
    agent = TaskAgent(model=model, chat_history_file=chat_history_path,
                      reasoning_effort=reasoning_effort, **extra)
    prediction, _ = agent.forward(inputs)
    print(f"[timing] question {question_id}: {time.time() - _t0:.1f}s (in-process)", flush=True)
    return prediction


def load_task_agent(agent_path: str):
    """
    agent_path can be:
      - a python file path: ./task_agent.py or /abs/path/task_agent.py
      - a module path: proofgrader.task_agent or my_pkg.my_agent
    Returns: TaskAgent class
    """
    # Case 1: looks like a file path or exists on disk
    if agent_path.endswith(".py") or os.path.exists(agent_path):
        abs_path = os.path.abspath(agent_path)
        spec = importlib.util.spec_from_file_location("agent_module", abs_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load spec from file: {abs_path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        if not hasattr(mod, "TaskAgent"):
            raise AttributeError(f"No TaskAgent found in file: {abs_path}")
        return mod.TaskAgent

    # Case 2: interpret as module path
    mod = importlib.import_module(agent_path)
    if not hasattr(mod, "TaskAgent"):
        raise AttributeError(f"No TaskAgent found in module: {agent_path}")
    return mod.TaskAgent

def _failure_phase(e):
    """Coarse isolation phase for eval_failures.jsonl (heuristic by design)."""
    s = str(e)
    if isinstance(e, subprocess.TimeoutExpired):
        return "question_timeout"
    if "Sandboxed TaskAgent failed" in s:
        return "sandboxed_agent"
    if "TaskAgent child" in s or "Trusted TaskAgent worker" in s:
        return "result_channel"
    return "unknown"


def _write_failure_summary(failures_path, failures, attempted):
    """Append ONE generation-level summary line to ``eval_failures.jsonl``.

    Per-question records are diagnostics; this line is the FACT the parent
    needs to tell an infrastructure break from model noise (docs/19 §12.54-A):
    a generation in which EVERY attempted question died with the SAME
    non-domain error (the observed shape: 20/20 ``UnboundLocalError``,
    per-question isolation turning it into blank predictions, score 0 — i.e.
    "the agent is bad") must not be indistinguishable from ordinary failures.
    ``all_failed`` plus a single dominant ``error_type`` is that signal.

    Advisory end to end: a write failure never fails the run, and an absent
    summary line means "no failures recorded" (absence = healthy, per the
    no-silent-fail / None-is-not-0 rule)."""
    error_types = {}
    for rec in failures or []:
        kind = str(rec.get("error_type") or "unknown")
        error_types[kind] = error_types.get(kind, 0) + 1
    summary = {
        "kind": "question_failures_summary",
        "attempted": int(attempted or 0),
        "failed": len(failures or []),
        "all_failed": bool(attempted) and len(failures or []) >= int(attempted),
        "error_types": error_types,
    }
    try:
        with open(failures_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
    except OSError as exc:  # audit sidecar only: never fail the run
        print(f"[WARN] failure summary not written ({failures_path}): {exc}",
              flush=True)
    return summary


def _dump_failure_log(evals_folder, qid, e):
    """Sidecar forensics: full captured streams; the JSONL record stays compact."""
    try:
        path = os.path.join(evals_folder, f"failure_{qid}.log")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"[{datetime.now().isoformat(timespec='seconds')}] {type(e).__name__}\n")
            for attr in ("stderr", "stdout"):
                v = getattr(e, attr, None)
                if isinstance(v, (bytes, bytearray)):
                    v = bytes(v).decode("utf-8", "replace")
                if v:
                    fh.write(f"--- {attr} ---\n{v}\n")
            fh.write("--- repr ---\n" + repr(e) + "\n")
    except Exception:
        # Forensics must never break the isolation path itself.
        pass


def _select_samples(dataset, question_id_col, num_samples,
                    sample_seed=None, anchor_ids=None):
    """Question selection with two modes (replaces the fixed prefix slice).

    - ``sample_seed is None``: legacy behaviour -- the first ``num_samples``
      rows of the file (deterministic prefix; kept as the explicit A/B base).
    - ``sample_seed is not None``: anchor rows first (present in the pool,
      dataset order, deduplicated, capped at half the budget), then the rest
      drawn without replacement from the remaining pool with
      ``random.Random(sample_seed)``. Deterministic for a given (seed, pool).

    Returns ``(selected_dataset, info)`` with audit fields in ``info``.
    """
    import random as _random
    if num_samples is None or num_samples <= 0:
        return dataset, {"mode": "all", "sample_seed": None,
                         "anchor_ids": [], "sampled_ids": []}
    if sample_seed is None:
        selected = dataset.iloc[:num_samples]
        return selected, {"mode": "legacy_prefix", "sample_seed": None,
                          "anchor_ids": [],
                          "sampled_ids": [str(v) for v in selected[question_id_col].tolist()]}
    ids = [str(v) for v in dataset[question_id_col].tolist()]
    anchor_req = [str(a) for a in (anchor_ids or [])]
    anchor_set = {}
    for pos, qid in enumerate(ids):
        if qid in anchor_req and qid not in anchor_set:
            anchor_set[qid] = pos
    anchor_positions = sorted(anchor_set.values())[: max(0, num_samples // 2)]
    n_anchor = len(anchor_positions)
    pool_positions = [p for p in range(len(ids)) if p not in set(anchor_positions)]
    n_rest = min(num_samples - n_anchor, len(pool_positions))
    rng = _random.Random(int(sample_seed))
    drawn = sorted(rng.sample(pool_positions, n_rest)) if n_rest > 0 else []
    positions = sorted(anchor_positions + drawn)
    selected = dataset.iloc[positions]
    return selected, {
        "mode": "seeded",
        "sample_seed": int(sample_seed),
        "anchor_ids": [ids[p] for p in anchor_positions],
        "sampled_ids": [str(v) for v in selected[question_id_col].tolist()],
    }


def harness(
    agent_path="./task_agent.py",
    output_dir="./outputs",
    run_id=None,
    domain="search_arena",
    num_samples=-1,
    save_interval=100,
    num_workers=5,
    resume_from=None,
    subset="",
    proofs_dname=None,
    model=None,
    dataset_root=None,
    questions_path=None,
    proxy_socket=None,
    proxy_token=None,
    reasoning_effort=None,
    sample_seed=None,
    anchor_ids=None,
):
    # Dynamically import functions based on the domain
    utils_prefix = domain.split("_", 1)[1] + "_" if domain.startswith("imo_") else ""
    domain_folder = domain.split('_')[0] if "imo_" in domain else domain
    utils_module_path = f"domains.{domain_folder}.{utils_prefix}utils"
    if domain == "polyglot":
        # domains/polyglot/utils.py is the pre-existing DGM docker-helper
        # module; the GAN question contract lives in gan_utils (Arch 2).
        utils_module_path = "domains.polyglot.gan_utils"
    utils_module = importlib.import_module(utils_module_path)
    format_input_dict = utils_module.format_input_dict
    question_id_col = utils_module.QUESTION_ID
    # Model is passed explicitly by the driver (from gan/framework/models.yaml).
    # No environment lookup, no fallback.
    if not model:
        raise ValueError(
            "domains.harness requires an explicit --model (resolved from "
            "gan/framework/models.yaml by the driver)."
        )

    # GAN calls provide questions_path and must always use the sandbox. Legacy
    # direct harness calls retain their original same-process behavior.
    sandbox_task_agent = questions_path is not None or dataset_root is not None
    TaskAgent = None if sandbox_task_agent else load_task_agent(agent_path)

    # Reserved cost keys of the task design (docs/10 §10): per-question budget
    # overrides + the effort override. The DESIGN KEY wins over the CLI/models
    # effort (both local and broker mode see the same design file); legacy
    # direct runs have no design file -> no overrides -> unchanged behaviour.
    cost_overrides = _design_cost_overrides()
    if cost_overrides and cost_overrides.get("reasoning_effort"):
        reasoning_effort = cost_overrides["reasoning_effort"]

    # Specify output folder
    if resume_from:
        output_folder = os.path.abspath(resume_from)
    else:
        run_id = (
            datetime.now().strftime("%Y%m%d_%H%M%S_%f") if run_id is None else run_id
        )
        output_folder = os.path.join(os.getcwd(), output_dir, run_id)

    # Create output folder
    evals_folder = os.path.join(output_folder, "agent_evals")
    os.makedirs(evals_folder, exist_ok=True)
    output_path = os.path.join(output_folder, "predictions.csv")
    failures_path = os.path.join(evals_folder, "eval_failures.jsonl")

    # Load existing predictions if available
    if os.path.exists(output_path):
        existing_df = pd.read_csv(output_path, dtype=str)
        # A prediction only counts as "done" if it is non-null AND non-blank;
        # blank predictions (e.g. after an isolated per-question failure) must be retried.
        _done = existing_df["prediction"].notna() & (
            existing_df["prediction"].astype(str).str.strip() != ""
        )
        completed_ids = set(existing_df[_done][question_id_col])
    else:
        existing_df = None
        completed_ids = set()

    # Get dataset
    if questions_path:
        dataset = pd.read_csv(questions_path, dtype=str)
    elif proofs_dname:
        dataset = pd.read_csv(os.path.join(proofs_dname, "predictions.csv"), dtype=str)
        dataset["Response"] = dataset["prediction"].copy()
        dataset.drop(columns=["prediction"], inplace=True)
        if domain == "imo_proof_grading":
            # Grade only proofs that the generation stage actually produced.
            # Blank rows are per-question timeout evidence, not incorrect proofs.
            dataset = dataset[
                dataset["Response"].notna()
                & (dataset["Response"].astype(str).str.strip() != "")
            ].copy()
    else:
        dataset = get_dataset(
            domain=domain, subset=subset, dataset_root=dataset_root,
        )
    if num_samples > 0:
        dataset, _sample_info = _select_samples(
            dataset, question_id_col, num_samples,
            sample_seed=sample_seed, anchor_ids=anchor_ids,
        )
        dataset = dataset.reset_index(drop=True)
        if _sample_info.get("mode") == "seeded":
            print(f"[sample] mode=seeded seed={_sample_info['sample_seed']} "
                  f"anchor={_sample_info['anchor_ids']} "
                  f"ids={_sample_info['sampled_ids']}")

    # Add a prediction column
    if existing_df is not None:
        dataset = dataset.merge(
            existing_df[[question_id_col, "prediction"]], on=question_id_col, how="left"
        )
    else:
        dataset["prediction"] = None

    predictions = dataset["prediction"].tolist()
    futures = []

    with ThreadPoolExecutor(max_workers=num_workers) as executor:
        for i, row in dataset.iterrows():
            pred = row["prediction"]
            is_done = pd.notna(pred) and str(pred).strip() != ""
            if is_done or row[question_id_col] in completed_ids:  # pyright: ignore
                continue
            futures.append(
                (
                    i,
                    executor.submit(
                        run_agent,
                        TaskAgent, model, row, evals_folder,
                        format_input_dict, question_id_col,
                        sandbox_task_agent, agent_path,
                        proxy_socket, proxy_token,
                        reasoning_effort=reasoning_effort,
                        cost_overrides=cost_overrides,
                    ),
                )
            )

        failures = []
        failures_written = 0

        def append_pending_failures():
            nonlocal failures_written
            if failures_written >= len(failures):
                return
            pending = failures[failures_written:]
            data = "".join(
                json.dumps(rec, ensure_ascii=False) + "\n" for rec in pending
            )
            with open(failures_path, "a", encoding="utf-8") as f:
                written = f.write(data)
                if written != len(data):
                    raise IOError("incomplete write to eval_failures.jsonl")
            # Advance only after the append and file close both succeed.
            failures_written = len(failures)

        for idx, future in futures:
            try:
                prediction = future.result()
            except Exception as e:
                # Per-question isolation: a single failure must not abort the batch.
                # Record a blank prediction (dropped by report -> lower coverage) and
                # log the failure for the record.
                prediction = ""
                try:
                    qid = dataset.at[idx, question_id_col]
                except Exception:
                    qid = str(idx)
                failures.append({
                    "idx": int(idx), "question_id": str(qid),
                    "error_type": type(e).__name__,
                    "error": summarize_error(e),
                    "phase": _failure_phase(e),
                })
                _dump_failure_log(evals_folder, str(qid), e)
            predictions[idx] = prediction

            if (idx + 1) % save_interval == 0:
                dataset["prediction"] = predictions
                output_columns = [question_id_col, "prediction"] if questions_path else None
                dataset.to_csv(output_path, index=False, columns=output_columns)
                append_pending_failures()
                print(f"Checkpoint saved to {output_path}")

    # Final save
    dataset["prediction"] = predictions
    output_columns = [question_id_col, "prediction"] if questions_path else None
    dataset.to_csv(output_path, index=False, columns=output_columns)
    print(f"Final predictions saved to {output_path}")

    if failures:
        append_pending_failures()
        _write_failure_summary(failures_path, failures, len(futures))
        print(f"{len(failures)} question(s) failed and were isolated (see eval_failures.jsonl)")

    return output_folder


if __name__ == "__main__":
    # Parse command-line arguments
    parser = argparse.ArgumentParser(
        description="Evaluate a system on the search arena dataset."
    )
    parser.add_argument(
        "--agent_path", type=str, default="./task_agent.py", help="Path to the agent"
    )
    parser.add_argument(
        "--output_dir", type=str, default="./outputs", help="Output directory"
    )
    parser.add_argument("--run_id", type=str, default=None, help="Run ID")
    parser.add_argument(
        "--domain",
        type=str,
        choices=[
            "search_arena",
            "paper_review",
            "polyglot",
            "balrog_babyai",
            "balrog_babaisai",
            "balrog_minihack",
            "balrog_nle",
            "genesis_go2walking",
            "genesis_go2walkback",
            "genesis_go2hop",
            "imo_grading",
            "imo_proof",
            "imo_proof_grading",  # To grade generated proofs with an agent
            "imo_challenge_adjudication",
            "imo_generation",
        ],
        required=True,
        help="Domain to evaluate",
    )
    parser.add_argument(
        "--num_samples",
        type=int,
        default=-1,
        help="Number of samples to evaluate, -1 for all",
    )
    parser.add_argument(
        "--save_interval", type=int, default=100, help="Save to CSV every n samples"
    )
    parser.add_argument(
        "--num_workers", type=int, default=5, help="Number of parallel workers"
    )
    parser.add_argument(
        "--episode_workers", type=int, default=None,
        help="Max PARALLEL EPISODES for episode-based domains that declare "
             "domains.yaml harness_episode_workers (balrog). None = no declared "
             "cap, which keeps the sandboxed path at one episode at a time.",
    )
    parser.add_argument(
        "--history_messages", type=int, default=None,
        help="Cross-step memory window in MESSAGES (upstream agent.max_text_history;"
             " one step = 2). 0 disables the window. None = keep the in-repo "
             "default from domains/balrog/config/config.yaml.",
    )
    parser.add_argument(
        "--history_max_chars", type=int, default=None,
        help="Cap on the rendered history block (oldest steps dropped first).",
    )
    parser.add_argument(
        "--resume_from",
        type=str,
        default=None,
        help="Path to an existing output folder to resume from",
    )
    parser.add_argument(
        "--subset", type=str, default="", help="Subset of the dataset to evaluate"
    )
    parser.add_argument(
        "--sample_seed", type=int, default=None,
        help="Seed for per-call question sampling (anchor core + seeded draw). "
             "Absent = legacy fixed prefix slice.",
    )
    parser.add_argument(
        "--anchor_ids", type=str, default="",
        help="Comma-separated question ids always included in the sample "
             "(paired core across runs); capped at half the sample budget.",
    )
    parser.add_argument(
        "--proofs_dname", type=str, default="", help="Path to the directory containing proofs to grade (for imo_proof_grading)"
    )
    parser.add_argument(
        "--model", type=str, required=True,
        help="Model id, resolved from gan/framework/models.yaml by the driver (passed explicitly; no env/fallback).",
    )
    parser.add_argument(
        "--dataset_root", type=str, default=None,
        help="Legacy benchmark root. Providing it requires sandboxed TaskAgent execution.",
    )
    parser.add_argument(
        "--questions_path", type=str, default=None,
        help="Questions-only CSV prepared by the GAN parent process.",
    )
    parser.add_argument("--proxy_socket", type=str, default=None)
    parser.add_argument("--proxy_token", type=str, default=None,
                        help="Legacy LOCAL transport (non-broker dev runs only); "
                             "secure launches pass --proxy_token_file instead.")
    parser.add_argument(
        "--reasoning_effort", type=str, default=None,
        help="Thinking-intensity knob for reasoning models, forwarded as the "
             "reasoning_effort body field (gateway contract: low|high|max). "
             "Validated against agent.llm_params.REASONING_EFFORTS; default = "
             "gateway default. Resolved from gan/framework/models.yaml by the "
             "GAN driver.",
    )
    parser.add_argument("--proxy_token_file", type=str, default=None)
    args = parser.parse_args()
    if args.reasoning_effort is not None:
        # Contract lives in the STDLIB-ONLY module (agent/llm_params): importing
        # agent.llm here would pull litellm, whose import-time load_dotenv
        # crashes under the restricted sandbox uid (.env is root-owned; the
        # sandbox can see it but not read it).
        from agent.llm_params import REASONING_EFFORTS
        if str(args.reasoning_effort).strip().lower() not in REASONING_EFFORTS:
            parser.error(f"--reasoning_effort must be one of {list(REASONING_EFFORTS)}")

    proxy_token = None
    if args.proxy_token_file:
        with open(args.proxy_token_file, "rb") as handle:
            raw_token = handle.read(4097)
        if (not raw_token or len(raw_token) > 4096 or b"\x00" in raw_token):
            parser.error("proxy token file is invalid")
        try:
            proxy_token = raw_token.decode("utf-8")
        except UnicodeDecodeError:
            parser.error("proxy token file is invalid")
        if not proxy_token.startswith("sk-gan-"):
            parser.error("proxy token file is invalid")

    if proxy_token is None and args.proxy_token:
        # Legacy LOCAL transport (non-broker dev runs); never combined with a
        # --proxy_token_file launch. The value rides argv only outside the
        # sandboxed broker path.
        proxy_token = args.proxy_token

    domain = args.domain
   # Make proofs_dname required for imo_proof_grading
    if domain == "imo_proof_grading" and not args.proofs_dname:
        parser.error("--proofs_dname is required when domain is 'imo_proof_grading'")

    # Human preferences domains
    if domain in ["search_arena", "paper_review", "imo_grading", "imo_proof",
                  "imo_proof_grading", "imo_challenge_adjudication", "imo_generation"]:
        output_folder = harness(
            agent_path=args.agent_path,
            output_dir=args.output_dir,
            run_id=args.run_id,
            domain=args.domain,
            num_samples=args.num_samples,
            save_interval=args.save_interval,
            num_workers=args.num_workers,
            resume_from=args.resume_from,
            subset=args.subset,
            proofs_dname=args.proofs_dname,
            model=args.model,
            dataset_root=args.dataset_root,
            questions_path=args.questions_path,
            proxy_socket=args.proxy_socket,
            proxy_token=proxy_token,
            reasoning_effort=args.reasoning_effort,
            sample_seed=args.sample_seed,
            anchor_ids=([a for a in (args.anchor_ids or "").split(",") if a.strip()]
                        or None),
        )

    # Polyglot (Arch 2): questions-only CSV + sandboxed TaskAgent + parent-side
    # docker eval. Same questions contract as the preference domains above --
    # without this dispatch branch the CLI fell through every elif and exited 0
    # without producing anything.
    elif domain == "polyglot":
        output_folder = harness(
            agent_path=args.agent_path,
            output_dir=args.output_dir,
            run_id=args.run_id,
            domain=args.domain,
            num_samples=args.num_samples,
            save_interval=args.save_interval,
            num_workers=args.num_workers,
            resume_from=args.resume_from,
            subset=args.subset,
            model=args.model,
            dataset_root=args.dataset_root,
            questions_path=args.questions_path,
            proxy_socket=args.proxy_socket,
            proxy_token=proxy_token,
            reasoning_effort=args.reasoning_effort,
        )

    # Balrog game domains
    elif "balrog" in domain:
        env_name = domain.split("_")[-1]
        # FAIL CLOSED on a balrog domain this framework does not wire (P1-8).
        # ``config.yaml`` names minihack / nle / crafter / textworld and argparse
        # accepts them, but only the domains below have a sandboxed per-step agent
        # factory. Falling through used to build the IN-PROCESS ``AgentFactory``
        # (no bwrap nesting, no scoped proxy token): with the package installed
        # that silently runs an untokened agent instead of failing. This list is
        # the harness-local copy of ``task_execution._SANDBOXED_BALROG_DOMAINS``
        # (the task child cannot import ``gan``); the offline guard test asserts
        # the two agree.
        if domain not in _SANDBOXED_BALROG_MODULES:
            raise RuntimeError(
                f"{domain} is not wired for the sandboxed balrog harness: only "
                f"{sorted(_SANDBOXED_BALROG_MODULES)} have a per-step agent "
                f"factory and an installer path. Refusing instead of silently "
                f"falling back to the in-process agent factory."
            )
        agent_factory = None
        if args.dataset_root is not None:
            _require_sandboxed_balrog_runtime(domain)
            # ``proxy_token`` (resolved above), NOT ``args.proxy_token``: in the
            # secure broker path the credential arrives as a sealed memfd and is
            # only visible through ``--proxy_token_file``, so ``args.proxy_token``
            # is None there. Passing the raw arg made every driver-mode balrog
            # launch die with "requires a scoped task proxy" (measured
            # 2026-11-04, first real round).
            agent_factory = _SandboxedBalrogAgentFactory(
                args.model,
                args.proxy_socket,
                proxy_token,
                args.reasoning_effort,
            )
        from domains.balrog.eval import harness_balrog
        # Episode plan (the balrog analogue of question sampling). The framework
        # ALREADY forwards both values for non-parent-scored domains
        # (task_broker.launch -> --sample_seed/--anchor_ids), but this branch
        # used to drop them, so every generation ran a fresh random episode set:
        # child-vs-parent was unpaired and the LCB parent selector had no anchor
        # evidence at all. ``anchor_ids`` are '<task>#<seed>' episode ids frozen
        # in ckpt/sample_seed.json; ``sample_seed`` derives the rotating half.
        episode_anchor_ids = [a for a in (args.anchor_ids or "").split(",") if a.strip()]

        config_dir = os.path.join(os.getcwd(), "./domains/balrog/config")
        # PARALLEL EPISODES (P2-16). This used to be ``1 if agent_factory is not
        # None else args.num_workers``: the sandboxed path was pinned to ONE
        # episode, so the evaluator's parallel implementation existed but no
        # deployment could reach it. The number is now DECLARED by the framework
        # (domains.yaml ``harness_episode_workers`` -> ``--episode_workers``) and
        # never exceeds ``--num_workers``; an undeclared cap still means 1, so a
        # domain that says nothing gets the old, safe behaviour.
        if agent_factory is None:
            eval_workers = args.num_workers
        elif args.episode_workers is None:
            eval_workers = 1
        else:
            eval_workers = max(1, min(int(args.episode_workers), int(args.num_workers)))
        with initialize_config_dir(config_dir=config_dir, version_base="1.1"):
            history_overrides = []
            if args.history_messages is not None:
                # 0 is a REAL value (window off), so this cannot be an `if value:`
                # test -- that would silently re-enable the default.
                history_overrides.append(
                    f"agent.max_text_history={int(args.history_messages)}")
            if args.history_max_chars is not None:
                history_overrides.append(
                    f"agent.history_max_chars={int(args.history_max_chars)}")
            cfg = compose(
                config_name="config",
                overrides=[
                    f"eval.output_dir={args.output_dir}",
                    f"eval.num_workers={eval_workers}",
                    f"envs.names={env_name}",
                    f"eval.run_id={args.run_id if args.run_id is not None else 'null'}",
                    f"model={args.model}",
                ]
                + history_overrides
                + (
                    [f"eval.num_episodes.{env_name}={args.num_samples}"]
                    if args.num_samples > 0
                    else []
                )
                + (
                    [f"eval.resume_from={args.resume_from}"]
                    if args.resume_from is not None
                    else []
                ),
            )
            output_folder = harness_balrog(
                cfg,
                agent_factory=agent_factory,
                sample_seed=args.sample_seed,
                anchor_ids=episode_anchor_ids,
            )
            # Save cfg in output folder
            from omegaconf import OmegaConf
            OmegaConf.save(config=cfg, f=os.path.join(output_folder, "config.yaml"))

    # Genesis Robotic Control Domains
    elif "genesis" in domain:
        from domains.genesis.eval import harness_genesis

        env_name = domain.split("_")[-1]
        root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        config_dir = os.path.join(root_dir, "domains/genesis/config")
        with initialize_config_dir(config_dir=config_dir, version_base="1.1"):
            num_workers = 1
            cfg = compose(
                config_name="config",
                overrides=[
                    f"eval.output_dir={args.output_dir}",
                    f"eval.num_workers={num_workers}",
                    f"envs.names={env_name}",
                    f"eval.run_id={args.run_id if args.run_id is not None else 'null'}",
                    f"utils.root_dir={root_dir}",
                    f"model={args.model}",
                ]
                + (
                    [f"eval.num_episodes.{env_name}={args.num_samples}"]
                    if args.num_samples > 0
                    else []
                )
            )
            output_folder = harness_genesis(cfg)
            # Save cfg in output folder
            from omegaconf import OmegaConf
            OmegaConf.save(config=cfg, f=os.path.join(output_folder, "config.yaml"))
