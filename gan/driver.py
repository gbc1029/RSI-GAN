"""Outer-loop driver (glue): one worker subprocess per outer.

The driver runs on the real repo (labels live here) and only orchestrates:
- materialize the per-run code tree once;
- spawn ``gan.outer_worker`` for each outer (cwd/PYTHONPATH = code_root);
- audit everything to ``logs/events.jsonl``.

Role self-edit patches are NOT applied here: they are applied + committed **by the
worker itself** (``loop._apply_self_patch`` ->
``code_repo.apply_self_patch``, allowlist + compile validated, rolled back on
failure; events ``self_improve_commit`` / ``self_improve_apply_failed``).
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from functools import wraps
import importlib
import json
import multiprocessing
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from typing import Any, Dict, List, Optional

from gan.framework import paths
from gan.framework.sandbox_etc import (
    SANDBOX_HOSTNAME,
    create_sandbox_etc,
    validate_sandbox_etc,
)


_OUTPUT_SOURCE_MARKERS = frozenset({
    ".env", ".git", "agent", "baselines", "datasets", "domains", "gan",
})

# Filesystems that are NOT Linux-native: a WSL mount of a Windows drive (9p /
# drvfs), plus the generic SMB/NFS-ish prefixes. Every sandboxed child process
# re-imports the interpreter's site-packages from scratch, so the prefix's
# read latency is multiplied by the number of child processes -- and a step-based
# domain (balrog) spawns one child PER ENVIRONMENT STEP.
_SLOW_FS_PREFIXES = ("/mnt/", "/media/", "/net/")

# Measured 2026-11-04 on this repo, same venv (`cp -a` byte copy), same host:
#   `import agent.llm`   ext4 3.0 s   vs   /mnt/d (drvfs) 67.5 s
#   `import litellm`     ext4 4.5 s   vs   /mnt/d (drvfs) 67.5 s
# Scripts: scripts/local/probe_import_cost.sh + probe_venv_fs.sh.
_SLOW_FS_MEASURED = ("measured 2026-11-04: `import agent.llm` costs 3.0s from an "
                     "ext4 prefix and 67.5s from the same venv under /mnt/d")


def _slow_prefix_note(prefix: str) -> Optional[str]:
    """Note when the interpreter prefix sits on a non-native filesystem.

    Corollary: `python3 -m venv` inside the repo (which lives on /mnt/d in WSL)
    puts ~1.3 GB of site-packages behind 9p, and every sandboxed child pays the
    import again. Correctness is unaffected -- this is a pure cost warning, so
    it never blocks a run.
    """
    real = os.path.realpath(prefix or "")
    if not real or not real.startswith(_SLOW_FS_PREFIXES):
        return None
    return (f"python prefix {real} is on a host-shared filesystem "
            f"({', '.join(_SLOW_FS_PREFIXES)}): every sandboxed child re-imports it "
            f"from scratch [{_SLOW_FS_MEASURED}]. A step-based domain pays this per "
            "STEP. Recreate the venv on a Linux-native path (e.g. /home/<user>/venv_nat, "
            "see README 'Setup') and run the driver with it.")


def _private_driver_umask(func: Any) -> Any:
    @wraps(func)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        previous = os.umask(0o077)
        try:
            return func(*args, **kwargs)
        finally:
            os.umask(previous)

    return wrapped


@contextmanager
def _clean_broker_start_environment():
    """Expose only non-secret process settings during spawn inheritance."""
    previous = dict(os.environ)
    allowed = {
        "PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ",
        "PYTHONDONTWRITEBYTECODE",
    }
    clean = {
        key: value for key, value in previous.items()
        if key in allowed or key.startswith("LC_")
    }
    clean.update({
        "HOME": "/tmp",
        "TMPDIR": "/tmp",
        "GAN_SECURE_MODE": "1",
        "PYTHONNOUSERSITE": "1",
        "PYTHON_DOTENV_DISABLED": "1",
    })
    os.environ.clear()
    os.environ.update(clean)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(previous)


def _sanitize_user_site_imports() -> None:
    """Remove user installs before privileged runtime imports and spawning."""
    import site

    os.environ["PYTHONNOUSERSITE"] = "1"
    raw_roots = site.getusersitepackages()
    roots = [raw_roots] if isinstance(raw_roots, str) else list(raw_roots or [])
    if os.name == "posix":
        raw_uid = os.environ.get("SUDO_UID", "")
        if raw_uid.isdigit():
            import pwd
            try:
                home = pwd.getpwuid(int(raw_uid)).pw_dir
            except KeyError:
                pass
            else:
                roots.append(os.path.join(
                    home, ".local", "lib",
                    f"python{sys.version_info.major}.{sys.version_info.minor}",
                    "site-packages",
                ))
    roots = [os.path.realpath(path) for path in roots if path]

    def in_user_site(path: str) -> bool:
        if not path:
            return False
        resolved = os.path.realpath(path)
        try:
            return any(os.path.commonpath([root, resolved]) == root
                       for root in roots)
        except ValueError:
            return False

    sys.path[:] = [path for path in sys.path if not in_user_site(path)]
    for name, module in list(sys.modules.items()):
        if name != "proofgrader" and not name.startswith("proofgrader."):
            continue
        if in_user_site(str(getattr(module, "__file__", "") or "")):
            sys.modules.pop(name, None)
    importlib.invalidate_caches()


def _validate_run_paths(repo_root: str, output_dir: str) -> tuple[str, str]:
    """Reject output trees that overlap the source or expose sensitive roots."""
    repo = os.path.realpath(os.path.abspath(os.path.expanduser(repo_root)))
    output_input = os.path.abspath(os.path.expanduser(output_dir))
    current = output_input
    while True:
        if os.path.lexists(current) and os.path.islink(current):
            raise RuntimeError(f"output_dir path must not contain a symlink: {current}")
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    output = os.path.realpath(output_input)
    if not os.path.isdir(repo):
        raise RuntimeError(f"repo_root is not an existing directory: {repo}")
    if output == os.path.abspath(os.path.sep):
        raise RuntimeError("output_dir must not be filesystem root")
    if os.name == "posix":
        tmp_root = os.path.realpath("/tmp")
        if os.path.commonpath([output, tmp_root]) == tmp_root:
            raise RuntimeError("output_dir must not be /tmp or below /tmp")
        repo_info = os.stat(repo, follow_symlinks=False)
        repo_identity = (repo_info.st_dev, repo_info.st_ino)
        current = output_input
        while not os.path.lexists(current):
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        while True:
            info = os.stat(current, follow_symlinks=False)
            if (info.st_dev, info.st_ino) == repo_identity:
                raise RuntimeError("output_dir is inside a bind-mounted repo_root alias")
            parent = os.path.dirname(current)
            if parent == current:
                break
            current = parent
        if os.path.exists(output):
            output_info = os.stat(output, follow_symlinks=False)
            output_identity = (output_info.st_dev, output_info.st_ino)
            current = repo
            while True:
                info = os.stat(current, follow_symlinks=False)
                if (info.st_dev, info.st_ino) == output_identity:
                    raise RuntimeError(
                        "output_dir is a bind-mounted alias of a repo_root ancestor"
                    )
                parent = os.path.dirname(current)
                if parent == current:
                    break
                current = parent
    homes = {os.path.realpath(os.path.expanduser("~"))}
    raw_uid = os.environ.get("SUDO_UID", "")
    if os.name == "posix" and raw_uid.isdigit():
        import pwd
        homes.add(os.path.realpath(pwd.getpwuid(int(raw_uid)).pw_dir))
    for home in homes:
        try:
            contains_home = os.path.commonpath([output, home]) == output
        except ValueError:
            contains_home = False
        if contains_home:
            raise RuntimeError(
                "output_dir must not be a home directory or contain one: "
                f"{output}"
            )
        if os.name == "posix" and os.path.exists(output):
            output_info = os.stat(output, follow_symlinks=False)
            output_identity = (output_info.st_dev, output_info.st_ino)
            current = home
            while True:
                info = os.stat(current, follow_symlinks=False)
                if (info.st_dev, info.st_ino) == output_identity:
                    raise RuntimeError(
                        "output_dir is a bind-mounted alias of a home ancestor"
                    )
                parent = os.path.dirname(current)
                if parent == current:
                    break
                current = parent
    try:
        overlap = os.path.commonpath([repo, output]) in {repo, output}
    except ValueError:
        overlap = False
    if overlap:
        raise RuntimeError(
            "output_dir must be a separate tree from repo_root "
            f"(repo_root={repo}, output_dir={output})"
        )
    if os.path.exists(output):
        if not os.path.isdir(output):
            raise RuntimeError("output_dir exists but is not a directory")
        present = sorted(name for name in _OUTPUT_SOURCE_MARKERS
                         if os.path.lexists(os.path.join(output, name)))
        if present:
            raise RuntimeError(
                "output_dir contains source/credential markers: "
                + ", ".join(present)
            )
    return repo, output


def _log_event(output_dir: str, event: Dict[str, Any]) -> None:
    from utils import trajectory_log
    trajectory_log.append(paths.events_path(output_dir), event)


def _load_events(output_dir: str) -> List[Dict[str, Any]]:
    from utils import trajectory_log
    ev_path = paths.events_path(output_dir)
    if not os.path.exists(ev_path):
        return []
    out: List[Dict[str, Any]] = []
    for line in trajectory_log.read_all(ev_path).splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _cost_role_of(e: Dict[str, Any]) -> str:
    # genid-scoped calls are the task child's; outer-scoped carry role directly.
    return "task" if e.get("scope_type") == "genid" else str(e.get("role") or "unknown")


def _cost_rollup(output_dir: str, *, label: str, since_ts: float = 0.0) -> float:
    """Log a per-outer llm-cost rollup event (root-side, from the proxy audit).

    ``delta`` covers calls since the previous rollup; ``cumulative`` covers the
    whole run. The per-call records stay in events.jsonl (single source); this
    is a monitoring convenience, never an authority.
    Returns the newest call timestamp seen (the next rollup's ``since_ts``)."""
    calls = [e for e in _load_events(output_dir) if e.get("type") == "llm_call"]

    def agg(items: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        for role in ("planner", "evaluator", "task", "unknown"):
            sel = [e for e in items if _cost_role_of(e) == role]
            if not sel:
                continue
            out[role] = {
                "calls": len(sel),
                "prompt_tokens": int(sum(e.get("prompt_tokens") or 0 for e in sel)),
                "completion_tokens": int(sum(e.get("completion_tokens") or 0 for e in sel)),
                "total_tokens": int(sum(e.get("total_tokens") or 0 for e in sel)),
                "latency_s": round(sum(e.get("latency_ms") or 0 for e in sel) / 1000.0, 1),
                "failures": sum(1 for e in sel if e.get("status") != 200),
            }
        return out

    delta_calls = [e for e in calls if (e.get("timestamp") or 0) > since_ts]
    _log_event(output_dir, {
        "type": "cost_rollup", "scope": label,
        "delta": agg(delta_calls),
        "cumulative": agg(calls),
        "delta_calls": len(delta_calls), "cumulative_calls": len(calls),
    })
    return max((e.get("timestamp") or 0.0 for e in calls), default=since_ts)


def _outer_env(base: Dict[str, str], *, task_broker_socket: str, outer: int,
               role_broker_socket: str,
               role_accounts: Dict[str, Dict[str, Any]],
               code_root: str,
               proxy_socket: Optional[str] = None) -> Dict[str, str]:
    """Return the small non-secret environment inherited by outer_worker."""
    del proxy_socket  # compatibility argument; the outer must not receive this endpoint
    allowed = {
        "PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
        "PYTHONPATH", "PYTHONDONTWRITEBYTECODE",
        "CUDA_VISIBLE_DEVICES",
        # litellm offline cost map (no github egress); set by run_gan.py
        "LITELLM_LOCAL_MODEL_COST_MAP",
    }
    env = {k: v for k, v in base.items()
           if k in allowed or k.startswith("LC_")}
    env["PYTHONPATH"] = code_root + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["GAN_SECURE_MODE"] = "1"
    env["PYTHON_DOTENV_DISABLED"] = "1"
    # Per-LLM-call client budget consumed by agent/llm.py (roles +, via the
    # task env allowlist, the task child). Must exceed the proxy upstream
    # timeout so a retry cannot overlap an orphaned upstream call.
    env["GAN_LLM_TIMEOUT_S"] = str(
        os.environ.get("GAN_LLM_TIMEOUT_S", "600"))
    env["GAN_TASK_BROKER_UNIX"] = task_broker_socket
    env["GAN_TASK_BROKER_OUTER"] = str(int(outer))
    env["GAN_ROLE_BROKER_UNIX"] = role_broker_socket
    for role in ("planner", "evaluator"):
        env[f"GAN_ROLE_{role.upper()}_UID"] = str(role_accounts[role]["uid"])
        env[f"GAN_ROLE_{role.upper()}_GID"] = str(role_accounts[role]["gid"])
    return env


def _add_empty_parents(command: List[str], path: str, created: set) -> None:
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


def _outer_worker_command(cmd: List[str], repo_root: str, output_dir: str,
                          code_root: str,
                          proxy_socket: Optional[str] = None,
                          task_broker_socket: Optional[str] = None,
                          role_broker_socket: Optional[str] = None,
                          env_mask_file: Optional[str] = None,
                          sandbox_etc_dir: Optional[str] = None) -> List[str]:
    """Run outer_worker in a no-network view with only its run inputs mounted."""
    del proxy_socket  # compatibility argument; role/task brokers mount it directly
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise RuntimeError(
            "GAN outer_worker network isolation requires bubblewrap ('bwrap'); "
            "refusing to run planner/evaluator with host networking")
    if not sandbox_etc_dir:
        raise RuntimeError("outer sandbox requires a sanitized /etc projection")
    sandbox_etc_dir = validate_sandbox_etc(sandbox_etc_dir)
    command = [
        bwrap, "--die-with-parent", "--new-session",
        "--unshare-all", "--unshare-net", "--cap-drop", "ALL",
        "--hostname", SANDBOX_HOSTNAME,
    ]
    created = {"/"}
    for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64"):
        if os.path.exists(path):
            command.extend(["--ro-bind", path, path])
            created.add(path)
    command.extend(["--ro-bind", sandbox_etc_dir, "/etc"])
    created.add("/etc")
    prefix = os.path.realpath(sys.prefix)
    if not any(prefix == root or prefix.startswith(root + os.sep)
               for root in ("/usr", "/bin", "/sbin", "/lib", "/lib64")):
        _add_empty_parents(command, prefix, created)
        command.extend(["--ro-bind", prefix, prefix])
        created.add(prefix)
    for source, target, mode in (
        (repo_root, repo_root, "--ro-bind"),
        (output_dir, output_dir, "--bind"),
        (code_root, code_root, "--bind"),
    ):
        if not os.path.exists(source):
            raise RuntimeError(f"outer sandbox bind source is missing: {source}")
        _add_empty_parents(command, target, created)
        command.extend([mode, source, target])
    sockets = []
    if task_broker_socket:
        sockets.append(task_broker_socket)
    if role_broker_socket:
        sockets.append(role_broker_socket)
    for socket_path in sockets:
        if not os.path.exists(socket_path):
            raise RuntimeError(f"outer sandbox bind source is missing: {socket_path}")
    if "/tmp" not in created:
        command.extend(["--dir", "/tmp"])
        created.add("/tmp")
    command.extend([
        "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
    ])
    created = {path for path in created if not path.startswith("/tmp/")}
    for socket_path in sockets:
        _add_empty_parents(command, socket_path, created)
        command.extend(["--ro-bind", socket_path, socket_path])
    if env_mask_file:
        if not os.path.isfile(env_mask_file):
            raise RuntimeError(f"outer sandbox env mask is missing: {env_mask_file}")
        for root in (repo_root, code_root):
            target = os.path.join(root, ".env")
            if os.path.isfile(target):
                command.extend(["--ro-bind", env_mask_file, target])
    command.extend(["--chdir", code_root, "--setenv", "HOME", "/tmp"])
    command.extend(cmd)
    return command


class _TaskBrokerController:
    def __init__(self, process: Any, control: Any) -> None:
        self.process = process
        self.control = control

    def register_outer(self, outer: int, budget: int) -> None:
        self.control.send({"op": "register", "outer": int(outer),
                           "budget": int(budget)})
        if not self.control.poll(10):
            raise RuntimeError("privileged task broker did not register the outer budget")
        response = self.control.recv()
        if not response.get("ok"):
            raise RuntimeError(f"privileged task broker registration failed: "
                               f"{response.get('error', 'invalid response')}")

    def activate_outer(self, outer: int, supervisor_pid: int) -> None:
        self.control.send({"op": "activate", "outer": int(outer),
                           "supervisor_pid": int(supervisor_pid)})
        if not self.control.poll(10):
            raise RuntimeError("privileged task broker did not activate the outer")
        response = self.control.recv()
        if not response.get("ok"):
            raise RuntimeError(f"privileged task broker activation failed: "
                               f"{response.get('error', 'invalid response')}")

    def release_outer(self, outer: int) -> None:
        self.control.send({"op": "release", "outer": int(outer)})
        if not self.control.poll(10):
            raise RuntimeError("privileged task broker did not release the outer")
        response = self.control.recv()
        if not response.get("ok"):
            raise RuntimeError(f"privileged task broker release failed: "
                               f"{response.get('error', 'invalid response')}")

    def close(self) -> None:
        try:
            self.control.send({"op": "shutdown"})
            if self.control.poll(10):
                self.control.recv()
        except (BrokenPipeError, EOFError, OSError):
            pass
        finally:
            self.control.close()
        self.process.join(timeout=10)
        if self.process.is_alive():
            print("[WARN] privileged task broker did not exit; it will receive "
                  "the configured parent-death signal when this driver exits")


class _RoleBrokerController:
    def __init__(self, process: Any, control: Any) -> None:
        self.process = process
        self.control = control

    def register_outer(self, outer: int,
                       proxy_tokens: Dict[str, Dict[str, str]]) -> None:
        self.control.send({"op": "register", "outer": int(outer),
                           "proxy_tokens": dict(proxy_tokens)})
        if not self.control.poll(10):
            raise RuntimeError("privileged role broker did not register the outer")
        response = self.control.recv()
        if not response.get("ok"):
            raise RuntimeError(f"privileged role broker registration failed: "
                               f"{response.get('error', 'invalid response')}")

    def activate_outer(self, outer: int, supervisor_pid: int) -> None:
        self.control.send({"op": "activate", "outer": int(outer),
                           "supervisor_pid": int(supervisor_pid)})
        if not self.control.poll(10):
            raise RuntimeError("privileged role broker did not activate the outer")
        response = self.control.recv()
        if not response.get("ok"):
            raise RuntimeError(f"privileged role broker activation failed: "
                               f"{response.get('error', 'invalid response')}")

    def release_outer(self, outer: int) -> None:
        self.control.send({"op": "release", "outer": int(outer)})
        if not self.control.poll(10):
            raise RuntimeError("privileged role broker did not release the outer")
        response = self.control.recv()
        if not response.get("ok"):
            raise RuntimeError(f"privileged role broker release failed: "
                               f"{response.get('error', 'invalid response')}")

    def close(self) -> None:
        try:
            self.control.send({"op": "shutdown"})
            if self.control.poll(10):
                self.control.recv()
        except (BrokenPipeError, EOFError, OSError):
            pass
        finally:
            self.control.close()
        self.process.join(timeout=10)
        if self.process.is_alive():
            print("[WARN] privileged role broker did not exit cleanly")


def _sudo_invoking_identity() -> tuple[int, int, str]:
    if os.name != "posix" or not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise RuntimeError(
            "secure TaskAgent launch requires running the driver through sudo"
        )
    raw_uid = os.environ.get("SUDO_UID", "")
    raw_gid = os.environ.get("SUDO_GID", "")
    if not raw_uid.isdigit() or not raw_gid.isdigit():
        raise RuntimeError("secure TaskAgent launch requires SUDO_UID and SUDO_GID")
    uid, gid = int(raw_uid), int(raw_gid)
    if uid == 0 or gid == 0:
        raise RuntimeError("secure TaskAgent launch refuses a root invoking identity")
    import pwd
    try:
        account = pwd.getpwuid(uid)
    except KeyError as exc:
        raise RuntimeError(f"sudo invoking uid {uid} does not exist") from exc
    if int(account.pw_gid) != gid:
        raise RuntimeError("SUDO_GID does not match the invoking user's primary gid")
    return uid, gid, account.pw_name


def _drop_driver_privileges(uid: int, gid: int, username: str) -> None:
    """Permanently return the orchestration process to the sudo caller."""
    import pwd
    home = pwd.getpwuid(uid).pw_dir
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    if os.geteuid() != uid or os.getegid() != gid:
        raise RuntimeError("driver failed to drop root privileges")
    os.environ.update({"HOME": home, "USER": username, "LOGNAME": username})


def _trusted_root_tool(name: str) -> str:
    """Resolve a root-owned, non-writable privilege-boundary executable."""
    candidate = shutil.which(name)
    if not candidate:
        raise RuntimeError(f"secure TaskAgent launch requires {name}")
    path = os.path.realpath(candidate)
    try:
        info = os.stat(path)
    except OSError as exc:
        raise RuntimeError(f"cannot stat trusted executable {path}: {exc}") from exc
    if (not os.path.isabs(path) or not stat.S_ISREG(info.st_mode) or
            info.st_uid != 0 or info.st_mode & 0o022 or
            not os.access(path, os.X_OK)):
        raise RuntimeError(
            f"secure TaskAgent launch rejects untrusted {name} executable: {path}"
        )
    return path


def _trusted_ipc_parent() -> str:
    """Choose a root-controlled parent that cannot rename the IPC directory."""
    for path in ("/run", "/tmp"):
        try:
            info = os.lstat(path)
        except OSError:
            continue
        if (stat.S_ISDIR(info.st_mode) and info.st_uid == 0
                and ((info.st_mode & 0o022) == 0
                     or (info.st_mode & stat.S_ISVTX) != 0)):
            return path
    raise RuntimeError("secure IPC requires a root-owned /run or sticky /tmp")


def _start_task_broker(socket_path: str, config: Dict[str, Any]) -> _TaskBrokerController:
    from gan.framework.task_broker import broker_process_main
    context = multiprocessing.get_context("spawn")
    parent_control, child_control = context.Pipe()
    process = context.Process(
        target=broker_process_main,
        args=(child_control, socket_path, config),
        name="rsi-gan-privileged-task-broker",
    )
    with _clean_broker_start_environment():
        process.start()
    child_control.close()
    if not parent_control.poll(10):
        process.terminate()
        process.join(timeout=5)
        raise RuntimeError("privileged task broker did not start")
    response = parent_control.recv()
    if not response.get("ok"):
        process.join(timeout=5)
        raise RuntimeError(f"privileged task broker failed to start: "
                           f"{response.get('error', 'invalid response')}")
    return _TaskBrokerController(process, parent_control)


def _start_role_broker(socket_path: str, config: Dict[str, Any]) -> _RoleBrokerController:
    from gan.framework.role_broker import broker_process_main
    context = multiprocessing.get_context("spawn")
    parent_control, child_control = context.Pipe()
    process = context.Process(
        target=broker_process_main,
        args=(child_control, socket_path, config),
        name="rsi-gan-privileged-role-broker",
    )
    with _clean_broker_start_environment():
        process.start()
    child_control.close()
    if not parent_control.poll(10):
        process.terminate()
        process.join(timeout=5)
        raise RuntimeError("privileged role broker did not start")
    response = parent_control.recv()
    if not response.get("ok"):
        process.join(timeout=5)
        raise RuntimeError(f"privileged role broker failed to start: "
                           f"{response.get('error', 'invalid response')}")
    return _RoleBrokerController(process, parent_control)


def _guard_layout(output_dir: str, layout: str, *, explicit: Optional[str],
                  migrate: bool) -> None:
    """Refuse an INFERRED layout change over an existing run (docs/20 §8.6).

    ``ensure_roots`` MIGRATES a legacy single tree to split on request. That is
    right for a deliberate one-time operator decision and wrong for a default
    that changed under an existing run: resuming an archived run after an
    upgrade would silently convert it. So a persisted manifest that disagrees
    with the requested layout is an error unless the operator named the layout
    explicitly AND asked to migrate.
    """
    from gan.framework import code_repo as _code_repo
    manifest_layout = _code_repo.read_manifest(output_dir).get("layout")
    if not manifest_layout or manifest_layout == layout:
        return
    if explicit is None:
        raise RuntimeError(
            f"this run was created with layout={manifest_layout!r} but the configured "
            f"layout is {layout!r}; pass --layout {manifest_layout} to keep running it, "
            f"or --layout {layout} --migrate-layout to convert it once (irreversible)")
    if not migrate:
        raise RuntimeError(
            f"--layout {layout} disagrees with this run's code manifest "
            f"(layout={manifest_layout!r}); add --migrate-layout to convert the run "
            f"once (git history is kept, the layout change is not reversible)")


def _restore_roles_commit(output_dir: str, roots: Any, code_root: str,
                          code: Dict[str, Any]) -> Dict[str, Any]:
    """Resume: put the roles repo back on the checkpointed commit (split layout).

    A resume restores the TASK commit; leaving the roles repo on its own HEAD
    would pair the checkpointed design/supernode with newer role code. Returns
    ``{restored, from, to, reason}`` — ``reason`` is one of ``no_record`` (an
    old checkpoint), ``same``, ``failed`` (git refused; the caller continues on
    HEAD and records it), or absent on success.
    """
    from gan.framework import code_repo
    want = (code or {}).get("roles_commit")
    if not want or roots is None or not getattr(roots, "roles", None):
        return {"restored": False, "reason": "no_record", "from": None, "to": want}
    out: Dict[str, Any] = {"restored": False, "from": None, "to": want}
    try:
        head = code_repo.current_commit(roots.roles)
    except Exception as e:  # noqa: BLE001 -- undefined tree: report, then continue
        out.update(reason="failed", error=f"{type(e).__name__}: {e}"[:200])
        return out
    out["from"] = head
    if head == want:
        out["reason"] = "same"
        return out
    try:
        code_repo.checkout(roots.roles, want)
        from gan.framework.compose import build_composed_view
        build_composed_view(roots.base, roots.task, roots.roles, code_root)
    except Exception as e:  # noqa: BLE001 -- advisory: the event carries the truth
        out.update(reason="failed", error=f"{type(e).__name__}: {e}"[:200])
        return out
    out["restored"] = True
    return out


def _materialize_run_roots(repo_root: str, output_dir: str, layout: str):
    """Materialize the run layout; returns (code_root, roots).

    ``code_root`` is what workers/roles RUN from: the single git tree, or the
    derived composed view (base+task+roles) in split layout (docs/12). ``roots``
    carries the per-owner repos for git-state routing (resume checkout).
    """
    from gan.build import ensure_roots
    roots = ensure_roots(repo_root, output_dir, layout)
    if layout == "split":
        from gan.framework.compose import build_composed_view
        code_root = paths.compose_root(output_dir)
        build_composed_view(roots.base, roots.task, roots.roles, code_root)
    else:
        code_root = roots.task
    return code_root, roots


def _clone_repo_at_commit(source: str, destination: str, commit: str) -> str:
    """Copy a run-local Git repository without sharing its object database."""
    from gan.framework import code_repo

    if os.path.exists(destination):
        raise FileExistsError(f"final-test code target already exists: {destination}")
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    proc = subprocess.run(
        ["git", "clone", "--no-hardlinks", source, destination],
        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"cannot clone incumbent code repository: {proc.stdout[-2000:]}")
    resolved = code_repo.resolve_ref(destination, str(commit))
    if not resolved:
        fetch = subprocess.run(
            ["git", "-C", destination, "fetch", source, str(commit)],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
        if fetch.returncode != 0 or not code_repo.resolve_ref(destination, str(commit)):
            raise RuntimeError(f"incumbent commit {commit!r} is unavailable in {source}")
    return code_repo.checkout_base(destination, str(commit))


def _materialize_incumbent_roots(evolution_run: str, output_dir: str,
                                 supernode: Dict[str, Any]):
    """Build a separate code checkout from one complete supernode."""
    from types import SimpleNamespace
    from gan.framework import code_repo

    layout = str(supernode.get("code_layout") or "single")
    commits = supernode.get("code_commits") or {}
    if layout not in {"single", "split"}:
        raise ValueError(f"unsupported incumbent code layout: {layout!r}")
    if any(not str(commits.get(role) or "").strip()
           for role in ("task", "planner", "evaluator")):
        raise ValueError("complete incumbent is missing one or more role commits")
    source_run = os.path.abspath(evolution_run)

    if layout == "single":
        source = paths.code_root(source_run)
        destination = paths.code_root(output_dir)
        task_commit = _clone_repo_at_commit(
            source, destination, str(commits["task"]))
        for role in ("planner", "evaluator"):
            role_commit = str(commits[role])
            if not code_repo.resolve_ref(destination, role_commit):
                fetch = subprocess.run(
                    ["git", "-C", destination, "fetch", source, role_commit],
                    text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                )
                if fetch.returncode != 0 or not code_repo.resolve_ref(destination, role_commit):
                    raise RuntimeError(f"incumbent {role} commit is unavailable")
            if not code_repo.is_ancestor(destination, role_commit, task_commit):
                raise RuntimeError(
                    f"single-tree supernode is inconsistent: {role} commit is not "
                    "an ancestor of its task commit")
        return destination, SimpleNamespace(
            layout="single", task=destination, roles=destination, base=None)

    source_task = paths.task_root(source_run)
    source_roles = paths.roles_root(source_run)
    source_base = paths.base_root(source_run)
    task_root = paths.task_root(output_dir)
    roles_root = paths.roles_root(output_dir)
    base_root = paths.base_root(output_dir)
    if str(commits["planner"]) != str(commits["evaluator"]):
        raise RuntimeError(
            "split-layout supernode has different planner/evaluator commits; "
            "one composed role tree cannot represent both")
    _clone_repo_at_commit(source_task, task_root, str(commits["task"]))
    _clone_repo_at_commit(source_roles, roles_root, str(commits["planner"]))
    if os.path.exists(base_root):
        raise FileExistsError(f"final-test base target already exists: {base_root}")
    shutil.copytree(source_base, base_root, copy_function=shutil.copy2)
    roots = SimpleNamespace(layout="split", task=task_root,
                            roles=roles_root, base=base_root)
    from gan.framework.compose import build_composed_view
    code_root = paths.compose_root(output_dir)
    build_composed_view(base_root, task_root, roles_root, code_root)
    return code_root, roots


def _launch_budget(cfg: Any, inner: Optional[int], *, paired_val: bool = False,
                   noop_repeats: int = 0,
                   challenge_adjudication: bool = False) -> tuple[int, int, int]:
    """Per-outer TASK LAUNCH budget: ``(inner_generations, eval_rounds, total)``.

    The privileged broker refills a launch counter per outer (``register_outer``)
    and EVERY task run of that outer consumes one: the main generations PLUS the
    fixed-root evaluation rounds (``loop._evaluate_supernode`` runs
    ``eval.eval_samples`` rounds on top of the inner loop, and only when outer
    selection is enabled). Sizing this to the inner count alone starved every
    evaluation launch with "task launch budget exhausted" -- observed as 108/108
    eval rounds failing across a 6-outer x 3-rep matrix while the main line
    looked perfectly healthy.

    ``--inner`` OVERRIDES ``loop.inner_max`` inside the worker (outer_worker sets
    ``cfg_overrides["loop"]["inner_max"]`` from it), so the budget must follow the
    value the worker will actually use: ``--inner 4`` against a yaml of 2 would
    otherwise allocate 3 launches and kill the 4th main generation with the very
    error this budget exists to prevent.

    The challenge-val round (``loop._challenge_val_round``, docs/21 §4.1) is a
    THIRD launch family and it was starved by exactly the same mistake: with
    ``inner_max: 2`` / ``eval_samples: 1`` the budget came out ``3`` and the cval
    round was the 4th launch of the outer, refused 2026-11-20 (run #6: gener-
    ations 0 and 1 consumed two, the core eval round the third, and
    ``challenge_val_round_failed: task launch budget exhausted`` ended the outer
    with a green main line and an empty ``challenge_val`` column). It costs at
    most ONE launch per outer -- it fires once at the outer boundary and only
    when that outer consumed a challenge -- so the term is ``1`` whenever the
    feature is enabled and the round is skipped for free otherwise. A budget is
    an UPPER bound, never an allocation: over-reserving one launch costs nothing
    (no eval runner / no consumed challenge = the launch never happens), while
    under-reserving silently kills the round.
    """
    inner_generations = (int(inner) if inner is not None
                         else int(cfg.get("loop.inner_max", 3)))
    eval_rounds = (max(0, int(cfg.get("eval.eval_samples", 3)))
                   if bool(cfg.get("outer_select.enabled", False)) else 0)
    # The IMO challenge protocol performs one candidate and one direct-parent
    # fixed-val run at the outer boundary.  They are ordinary task-broker
    # launches, but are not part of ``eval.eval_samples`` and therefore need
    # their own explicit reservation.
    paired_val_rounds = (2 + max(0, int(noop_repeats))
                         if paired_val else 0)
    # At most one fixed adjudicator batch is launched after each inner task.
    # The first generation normally has no parent challenge, but reserving the
    # full inner count keeps resume/branch selection within a simple hard cap.
    adjudication_rounds = inner_generations if challenge_adjudication else 0
    challenge_val_rounds = (1 if bool(cfg.get("challenge.enabled", False))
                            and not challenge_adjudication else 0)
    extra_rounds = eval_rounds + paired_val_rounds + adjudication_rounds + challenge_val_rounds
    return inner_generations, extra_rounds, inner_generations + extra_rounds


def _resolve_eval_subset(raw: str, domain_config: Any) -> tuple[str, str]:
    """Three-state resolution of the fixed-root evaluation question set.

    Returns ``(subset, source)``:
      - explicit name  -> ``(name, "explicit")`` -- verbatim, legacy behaviour;
      - none/off/false -> `("", "explicit_off")` -- the operator disabled the
        fixed-root evaluation even though the domain may declare a val set;
      - "" (loop.yaml default) -> inherit the domain's ``val_subset``
        declaration (domains.yaml, full file stem):
        `("declared-stem", "domain_declaration")`, or
        `("", "domain_undeclared")` when the domain has no val set.
    Pure (no I/O) so the offline tests can drive it directly.
    """
    raw = str(raw or "").strip()
    if raw.lower() in ("none", "off", "false"):
        return "", "explicit_off"
    if raw:
        return raw, "explicit"
    declared = str((domain_config or {}).get("val_subset") or "").strip()
    if declared:
        return declared, "domain_declaration"
    return "", "domain_undeclared"


@_private_driver_umask
def run_gan_driver(
    repo_root: str,
    output_dir: str,
    domains: List[str],
    subset: str = "_filtered_100_train",
    num_samples: int = 2,
    inner: Optional[int] = None,
    cfg_overrides: Optional[dict] = None,
    preflight: bool = False,
    resume: bool = False,
    force: bool = False,
    layout: Optional[str] = None,
    migrate_layout: bool = False,
    final_test_manifest: Optional[str] = None,
) -> str:
    _sanitize_user_site_imports()
    from gan.framework import checkpoint as ckpt_mod
    from gan.framework import models as model_registry
    from gan.framework import task_execution as task_execution
    from gan.framework.llm_proxy import ParentLLMProxy
    from gan.framework.loader import load_gan_loop_config, load_registry, resolve_domain

    if resume and force:
        raise ValueError("--resume and --force are mutually exclusive")

    final_test = None
    if final_test_manifest:
        manifest_path = os.path.abspath(final_test_manifest)
        with open(manifest_path, "r", encoding="utf-8") as stream:
            final_test = json.load(stream)
        if not isinstance(final_test, dict) or int(final_test.get("version") or 0) != 1:
            raise ValueError("unsupported or malformed final-test manifest")
        if resume or force:
            raise ValueError("final-test mode cannot resume or force an evolution run")

    cfg = load_gan_loop_config(cfg_overrides)
    # Layout precedence: EXPLICIT argument (--layout) > loop.yaml. The persisted
    # code manifest then decides alone whether that is legal (_guard_layout), so
    # an existing run is never silently converted by a changed default.
    explicit_layout = str(layout) if layout else None
    layout = explicit_layout or str(cfg.get("loop.code_layout", "single"))
    if layout not in ("single", "split"):
        raise ValueError(f"layout must be 'single' or 'split' (got {layout!r})")
    G = int(cfg.get("loop.outer_generations", 2))
    if final_test:
        selected = final_test.get("selected") or {}
        layout = str(selected.get("code_layout") or layout)
        num_samples = int((final_test.get("final_test") or {}).get(
            "episodes_per_task") or num_samples)
    # Per-outer launch budget (main generations + evaluation rounds); see
    # _launch_budget for why both terms and the --inner override matter.
    I_max, eval_rounds, task_launch_budget = _launch_budget(cfg, inner)
    task_llm_calls_per_question = int(
        cfg.get("loop.task_llm_max_calls_per_question", 64))
    if task_llm_calls_per_question < 1:
        raise ValueError("loop.task_llm_max_calls_per_question must be positive")
    repo_root, output_dir = _validate_run_paths(repo_root, output_dir)
    _guard_layout(output_dir, layout, explicit=explicit_layout,
                  migrate=bool(migrate_layout))
    env_file = os.path.join(repo_root, ".env")
    if os.path.isfile(env_file):
        from dotenv import load_dotenv
        load_dotenv(dotenv_path=env_file, override=False)
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"

    # Domain shape checks (the ONLY default lives in scripts/run_gan.py; here the
    # value is required input). Empty/None and multi-value both fail fast before
    # any task execution. Multi-domain evaluation is not implemented yet.
    if not domains or not [d for d in domains if str(d).strip()]:
        raise ValueError(f"--domains is required and must be non-empty (got {domains!r}); "
                         f"refusing to run without an explicit task domain")
    if len(domains) != 1:
        raise ValueError(f"--domains accepts exactly one domain (got {domains}); "
                         f"multi-domain evaluation is not implemented yet")
    domain = domains[0].strip() if isinstance(domains[0], str) else domains[0]
    if not domain:
        raise ValueError(f"--domains parses to an empty domain (got {domains!r})")
    domain = str(domain)
    if final_test:
        if str(final_test.get("domain") or "") != domain:
            raise ValueError("final-test manifest domain does not match the requested domain")
        manifest_dir = os.path.dirname(os.path.abspath(final_test_manifest))
        requested_output = os.path.abspath(output_dir)
        if os.path.normcase(manifest_dir) != os.path.normcase(requested_output):
            raise ValueError("final-test manifest must be stored in output_dir")
        if os.path.isdir(os.path.join(requested_output, "ckpt")):
            raise FileExistsError("final-test output already has a ckpt directory")
    reg = load_registry()
    registered = set((reg.get("domains", {}) or {}).keys())
    families = set((reg.get("families", {}) or {}).keys())
    unregistered = domain not in registered and not any(
        domain.startswith(family) for family in families
    )
    if unregistered:
        raise ValueError(
            f"domain {domain!r} has no registered sandbox profile; refusing secure launch"
        )
    # Fail-closed on a domain the FRAMEWORK cannot serve end to end (P1-8): the
    # upstream balrog config also names minihack / nle / crafter / textworld, but
    # only babyai / babaisai have a sandboxed per-step agent factory, a
    # domains.yaml section and an installer. Without this check the run passed
    # validation and only failed later inside the harness -- or, with the package
    # installed, fell back to an UNTOKENED in-process agent.
    runnable_error = task_execution.domain_runnable_error(domain)
    if runnable_error:
        raise ValueError(runnable_error)
    domain_config = resolve_domain(reg, domain)
    if final_test:
        final_plan = final_test.get("final_test") or {}
        episode_tasks = [str(task) for task in (domain_config.get("episode_tasks") or [])]
        if not episode_tasks:
            raise ValueError("independent final-test mode currently requires an episode domain")
        if [str(task) for task in (final_plan.get("tasks") or [])] != episode_tasks:
            raise ValueError("final-test manifest tasks do not match domains.yaml")
        seed_check = {
            "final_episode_ids": list(final_plan.get("episode_ids") or []),
            "final_episodes_per_task": int(final_plan.get("episodes_per_task") or 0),
        }
        task_execution.final_episode_launch(seed_check, domain_config)
    sandbox_profile = task_execution.validate_domain_sandbox_profile(
        domain, domain_config.get("sandbox"), repo_root,
    )
    # Evaluation question set (loop.yaml eval.subset / eval.anchor_k). Read and
    # validated HERE, before any proxy / code-root / broker side effect, because
    # the fixed-root evaluation runs a question set that is INDEPENDENT of the
    # main line and the root-side broker pins ``num_samples`` for every harness
    # launch: an over-sized evaluation set would be silently truncated by the
    # harness re-slice, so it is refused instead.
    #
    # eval.subset is THREE-STATE (2026-10-28 declared-val redesign, docs/15
    # §12.5): the loop.yaml default "" inherits the domain's own ``val_subset``
    # declaration in domains.yaml (full dataset file stem; polyglot resolves
    # subsets/<stem>.json, CSV domains domains/<folder>/<stem>.csv) -- so the
    # val split is framework-native instead of an operator-side --set. An
    # explicit name wins verbatim (legacy --set keeps working); the sentinel
    # none/off/false explicitly DISABLES the fixed-root evaluation even when
    # the domain declares a val set. A domain without a declaration disables
    # the evaluation LOUDLY (event below) instead of resolving a broken name.
    # The resolved name is what the seed file, the worker pin and the regime
    # guard all see -- loop.py never sees the empty/inherit state.
    eval_section = cfg.get("eval") or {}
    eval_anchor_k = max(0, int(eval_section.get("anchor_k") or 0))
    eval_subset, eval_subset_source = _resolve_eval_subset(
        str(eval_section.get("subset") or ""), domain_config)
    # Episode domains size their fixed-root evaluation DIFFERENTLY: there is no
    # question dataset to hold out, so the evaluation set is a frozen list of
    # (task, episode seed) pairs -- ``eval_episodes_per_task`` episodes for every
    # declared task. ``eval.episodes_per_task`` is three-state like
    # ``eval.subset``: null/absent = inherit ``domains.yaml
    # eval_episodes_per_task``, 0 = explicitly off, >0 = explicit override.
    _raw_eval_episodes = eval_section.get("episodes_per_task", None)
    eval_episodes_per_task = task_execution.episode_eval_budget(
        domain_config,
        None if _raw_eval_episodes in (None, "", "auto")
        else int(_raw_eval_episodes),
    )
    # NOTE: the eval_subset_resolved EVENT is logged POST-drop, right after the
    # output_dir ownership check below. Every write into output_dir must belong
    # to the post-drop caller uid: logging it HERE (still root) created
    # logs/events.jsonl root-owned, and the first post-drop append died with
    # PermissionError(13) before any other artifact (small_1029_231632,
    # 2026-10-29). The values stay in locals; the anchor_k refusal below stays
    # pre-drop so a bad pair never reaches the sandbox layer.
    eval_questions = eval_anchor_k if (eval_subset and eval_anchor_k) else 0
    # The evaluation launch must fit the SAME per-outer budgets as the main line;
    # for an episode domain the evaluation's per-task episode count is its
    # "question count" (see episode_eval_budget -- NOT capped by num_samples
    # because nothing re-slices the list).
    eval_questions = max(eval_questions, int(eval_episodes_per_task or 0))
    if eval_questions > int(num_samples) and eval_subset and eval_anchor_k:
        raise ValueError(
            f"eval.anchor_k ({eval_questions}) exceeds --num_samples "
            f"({int(num_samples)}): the root-side task broker pins num_samples for "
            f"every harness launch and would truncate the evaluation set silently. "
            f"Raise --num_samples or lower eval.anchor_k.")

    owner_uid, owner_gid, owner_username = _sudo_invoking_identity()
    sandbox_username = os.environ.get("GAN_TASK_SANDBOX_USER", "").strip()
    if not sandbox_username:
        raise RuntimeError("GAN_TASK_SANDBOX_USER must name the TaskAgent system user")
    import pwd
    try:
        sandbox_account = pwd.getpwnam(sandbox_username)
    except KeyError as exc:
        raise RuntimeError(f"sandbox user {sandbox_username!r} does not exist") from exc
    if int(sandbox_account.pw_uid) == 0:
        raise RuntimeError("TaskAgent sandbox user must not be root")
    role_accounts = {}
    for role, default_user in (("planner", "rsi_gan_planner"),
                               ("evaluator", "rsi_gan_evaluator")):
        env_name = f"GAN_{role.upper()}_SANDBOX_USER"
        username = os.environ.get(env_name, default_user).strip()
        try:
            account = pwd.getpwnam(username)
        except KeyError as exc:
            raise RuntimeError(f"role sandbox user {username!r} does not exist") from exc
        if int(account.pw_uid) == 0:
            raise RuntimeError(f"{role} sandbox user must not be root")
        role_accounts[role] = {"username": username, "uid": int(account.pw_uid),
                               "gid": int(account.pw_gid)}
    role_uids = {entry["uid"] for entry in role_accounts.values()}
    if len(role_uids) != 2 or int(sandbox_account.pw_uid) in role_uids or owner_uid in role_uids:
        raise RuntimeError("planner/evaluator/task/owner identities must be distinct")

    setpriv_path = _trusted_root_tool("setpriv")
    setfacl_path = _trusted_root_tool("setfacl")
    bwrap_path = _trusted_root_tool("bwrap")

    python_executable = os.path.realpath(sys.executable)
    python_prefix = os.path.realpath(sys.prefix)
    if not os.path.isfile(python_executable) or not os.access(python_executable, os.X_OK):
        raise RuntimeError(f"trusted Python executable is not executable: {python_executable}")
    if os.path.commonpath([python_prefix, python_executable]) != python_prefix:
        raise RuntimeError("trusted Python executable is outside its canonical prefix")
    # Cost warning only (never fatal): a slow prefix makes every sandboxed child
    # pay the import again. See _slow_prefix_note for the measured numbers.
    slow_prefix_note = _slow_prefix_note(python_prefix)
    if slow_prefix_note:
        print(f"WARNING: {slow_prefix_note}", flush=True)
    if domain == "imo_proof":
        task_execution._require_sandboxable_proofgrader(
            "proofgrader.task_agent", trusted_prefix=python_prefix)
        if bool(cfg.get("challenge.enabled", False)):
            from domains.imo.challenge_contract import PROTOCOL_VERSION
            task_execution._require_sandboxable_proofgrader(
                "proofgrader.challenge_agent", trusted_prefix=python_prefix, expected_protocol=PROTOCOL_VERSION)

    models = {
        "task": model_registry.resolve("gan.task"),
        "planner": model_registry.resolve("gan.planner"),
        "evaluator": model_registry.resolve("gan.evaluator"),
    }
    adjudicator_entry = None
    if domain == "imo_proof" and bool(cfg.get("challenge.enabled", False)):
        adjudicator_entry = model_registry.resolve_entry("domains.imo_challenge_adjudication")
        models["challenge_adjudicator"] = adjudicator_entry["model"]
    proxy_dir = tempfile.mkdtemp(prefix="rsi-gan-proxy-", dir=_trusted_ipc_parent())
    os.chmod(proxy_dir, 0o711)
    try:
        sandbox_etc_dir = create_sandbox_etc(
            proxy_dir,
            owner=(owner_uid, owner_gid),
            task=(int(sandbox_account.pw_uid), int(sandbox_account.pw_gid)),
            planner=(int(role_accounts["planner"]["uid"]),
                     int(role_accounts["planner"]["gid"])),
            evaluator=(int(role_accounts["evaluator"]["uid"]),
                       int(role_accounts["evaluator"]["gid"])),
        )
    except Exception:
        shutil.rmtree(proxy_dir, ignore_errors=True)
        raise
    proxy_socket = os.path.join(proxy_dir, "p.sock")
    task_broker_socket = os.path.join(proxy_dir, "task.sock")
    role_broker_socket = os.path.join(proxy_dir, "role.sock")
    env_mask_file = os.path.join(proxy_dir, "empty.env")
    llm_client_timeout_s = float(cfg.get("loop.llm_client_timeout_s", 600))
    llm_proxy_timeout_s = float(cfg.get("loop.llm_proxy_timeout_s", 550))
    if (llm_proxy_timeout_s <= 0 or llm_client_timeout_s <= 0
            or llm_proxy_timeout_s >= llm_client_timeout_s):
        raise ValueError(
            "LLM timeouts must satisfy 0 < loop.llm_proxy_timeout_s "
            "< loop.llm_client_timeout_s")
    proxy = ParentLLMProxy(
        output_dir, proxy_socket,
        models=models,
        # Must stay below the client per-call budget (GAN_LLM_TIMEOUT_S,
        # default 600s). Otherwise the client retries while the old upstream
        # request is still running, creating overlap and a late broken pipe.
        timeout=llm_proxy_timeout_s,
        socket_uids=[
            int(sandbox_account.pw_uid),
            int(role_accounts["planner"]["uid"]),
            int(role_accounts["evaluator"]["uid"]),
        ],
        setfacl_path=setfacl_path,
    )
    proxy_control_token = proxy.issue_framework_scope(0, peer_uid=0)
    safe_broker_env = {
        key: value for key, value in os.environ.items()
        if key in {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ",
                   "PYTHONDONTWRITEBYTECODE"} or key.startswith("LC_")
    }
    domain_cfg = resolve_domain(reg, domain)
    safe_broker_env["GAN_SECURE_MODE"] = "1"
    safe_broker_env["PYTHONNOUSERSITE"] = "1"
    safe_broker_env["PYTHON_DOTENV_DISABLED"] = "1"
    # Per-outer budgets must cover the LARGER of the main-line and evaluation
    # question sets -- otherwise every evaluation launch is refused ("task
    # launch budget exhausted") or killed by a too-short wall clock. The
    # evaluation set itself was resolved + bounded above, before any side effect.
    questions_per_run = max(int(num_samples), eval_questions)
    # Harness wall budget: THE shared formula (task_execution.harness_total_timeout)
    # -- the broker registration and the outer worker's per-generation harness
    # wait must never disagree (they were two hand-copied formulae that agreed
    # only by coincidence of config; drift lesson). The helper applies the
    # ``harness_timeout_s`` precedence itself. Fed with ``questions_per_run``
    # rather than ``num_samples`` so the fixed-root evaluation rounds, which may
    # run a LARGER question set, fit in the same budget.
    harness_timeout = task_execution.harness_total_timeout(
        domain_cfg, int(questions_per_run))
    harness_num_workers = int(domain_cfg.get("harness_num_workers", 5))
    if harness_num_workers < 1:
        raise ValueError(f"domain {domain!r} harness_num_workers must be positive")
    broker_config = {
        "output_dir": output_dir,
        "repo_root": repo_root,
        "domain": domain,
        "subset": subset,
        "num_samples": int(num_samples),
        "model": models["task"],
        "adjudicator_entry": adjudicator_entry,
        # Same models.yaml entry as ``model``; resolve_entry() validated it at
        # startup. Rides the broker config (like the model), never the env.
        "reasoning_effort": model_registry.resolve_entry("gan.task").get("reasoning_effort"),
        # The broker builds the task env ITSELF, so the per-question wall and
        # the per-call client budget must be pinned here: without them the
        # harness silently fell back to its 300s default (invisible for
        # paper_review, whose domain value IS 300; search_arena 600 / imo 1200
        # were being cut to 300 despite the parent-side total budget).
        # ONE resolver (task_execution.question_timeout) also REFUSES a budget
        # that cannot host the child's own retry chain -- see its docstring.
        "question_timeout_s": task_execution.question_timeout(
            domain_cfg, default=cfg.get("loop.question_timeout_s", 300),
            llm_client_timeout_s=llm_client_timeout_s),
        "llm_client_timeout_s": llm_client_timeout_s,
        "harness_num_workers": harness_num_workers,
        "python": python_executable,
        "python_prefix": python_prefix,
        "timeout": harness_timeout,
        "task_brief": (domain_cfg.get("task_brief") or ""),
        "response_contract": task_execution.derive_response_contract(domain, domain_cfg),
        "parent_scored": task_execution.uses_parent_scoring(domain),
        # Question-sampling scheme (loop.yaml sampling.*). The broker reads the
        # run-persistent seed file at launch time (per generation) so a resume
        # reuses the same base seed without restart-order constraints.
        "sampling_mode": str((cfg.get("sampling") or {}).get("mode", "seeded")),
        "challenge_enabled": bool(cfg.get("challenge.enabled", False)),
        "sandbox_profile": sandbox_profile,
        "owner_uid": owner_uid,
        "owner_gid": owner_gid,
        "setpriv": setpriv_path,
        "setfacl": setfacl_path,
        "bwrap": bwrap_path,
        "sandbox_username": sandbox_username,
        "sandbox_uid": int(sandbox_account.pw_uid),
        "proxy_socket": proxy_socket,
        "proxy_control_token": proxy_control_token,
        "sandbox_etc_dir": sandbox_etc_dir,
        # THE shared budget formula (task_execution.task_llm_call_budget):
        # a domain that spends many calls per sample unit (balrog: one agent
        # session per episode AND per step) declares
        # ``task_llm_calls_per_sample``; everything else keeps the historical
        # num_samples x task_llm_max_calls_per_question exactly.
        "task_llm_max_calls": task_execution.task_llm_call_budget(
            domain_cfg, int(questions_per_run), task_llm_calls_per_question),
        "base_env": safe_broker_env,
    }
    try:
        task_broker = _start_task_broker(task_broker_socket, broker_config)
    except Exception:
        shutil.rmtree(proxy_dir, ignore_errors=True)
        raise
    try:
        role_broker = _start_role_broker(role_broker_socket, {
            "output_dir": output_dir,
            "code_root": (paths.compose_root(output_dir)
                          if layout == "split" else paths.code_root(output_dir)),
            # The role runtime projection is assembled from the AUTHORS of each
            # file, not from the derived composed view (docs/20 §8.5): a
            # projection that dereferences the overlay could not tell a fresh
            # overlay from a stale one, and `gan/design/schema_ext/<role>.json`
            # would silently be base's INITIAL snapshot. Pure path derivation
            # (like code_root above) — the repos are materialized later.
            "repo_roots": ({"base": paths.base_root(output_dir),
                            "task": paths.task_root(output_dir),
                            "roles": paths.roles_root(output_dir)}
                           if layout == "split" else None),
            "owner_uid": owner_uid,
            "owner_gid": owner_gid,
            "accounts": role_accounts,
            "python": python_executable,
            "python_prefix": python_prefix,
            "setpriv": setpriv_path,
            "setfacl": setfacl_path,
            "bwrap": bwrap_path,
            "proxy_socket": proxy_socket,
            "proxy_control_token": proxy_control_token,
            "llm_timeout_s": str(os.environ.get("GAN_LLM_TIMEOUT_S", "600")),
            "ipc_dir": proxy_dir,
            "sandbox_etc_dir": sandbox_etc_dir,
        })
    except Exception:
        task_broker.close()
        shutil.rmtree(proxy_dir, ignore_errors=True)
        raise
    try:
        with open(env_mask_file, "w", encoding="utf-8"):
            pass
        os.chmod(env_mask_file, 0o444)
        proxy.bind()
        # Ownership reconcile BEFORE the drop (still root here): a pre-drop
        # failure path (or the d7aa7d9 regression itself) may have left
        # root-owned files inside output_dir; if logs/events.jsonl stayed
        # root-owned the first post-drop append would die with
        # PermissionError(13) and every retry of the SAME output_dir would too.
        # Only root-owned entries are handed over; ganop-owned files are never
        # touched.
        _events_path = paths.events_path(output_dir)
        for _p in (os.path.dirname(_events_path), _events_path):
            try:
                _info = os.stat(_p)
            except OSError:
                continue
            if _info.st_uid != 0:
                continue
            try:
                os.chown(_p, owner_uid, owner_gid)
            except OSError:
                pass
        _drop_driver_privileges(owner_uid, owner_gid, owner_username)
        os.makedirs(output_dir, exist_ok=True)
        output_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        output_fd = os.open(output_dir, output_flags)
        try:
            output_info = os.fstat(output_fd)
            if (not stat.S_ISDIR(output_info.st_mode)
                    or output_info.st_uid != owner_uid):
                raise RuntimeError(
                    "output_dir has an unexpected owner or type after privilege drop"
                )
            os.fchmod(output_fd, 0o700)
        finally:
            os.close(output_fd)
        if not os.access(output_dir, os.R_OK | os.W_OK | os.X_OK):
            raise RuntimeError(
                f"sudo invoking user cannot read/write/traverse output_dir: {output_dir}"
            )

        # First event of the run -- logged as the POST-drop identity. The
        # pre-drop startup runs as root and must not create anything inside
        # output_dir (see the eval resolution note above).
        _log_event(output_dir, {"type": "eval_subset_resolved", "domain": domain,
                                "source": eval_subset_source,
                                "subset": eval_subset or None,
                                "anchor_k": eval_anchor_k or None,
                                "episodes_per_task": eval_episodes_per_task or None})

        # Re-entry policy. Follow the newest completed attempt.
        newest = ckpt_mod.newest_outer_snapshot(output_dir)
        if newest and not (resume or force):
            raise RuntimeError(
                f"output_dir already contains outer snapshot(s) (latest completed "
                f"outer = {newest['index']}); re-running from outer 1 would pollute "
                f"the tree/UCB. Use --resume to continue at outer {newest['index'] + 1}, "
                f"or --force to re-run from outer 1 (legacy duplicate-prone behaviour, "
                f"explicit escape hatch).")

        if final_test:
            code_root, roots = _materialize_incumbent_roots(
                str(final_test["evolution_run"]), output_dir,
                dict(final_test["selected"]))
        else:
            code_root, roots = _materialize_run_roots(repo_root, output_dir, layout)

        # Question-sampling scheme (loop.yaml sampling.*). Created post-drop so
        # the seed file is owned by the run owner; idempotent across resume.
        sampling_cfg = cfg.get("sampling") or {}
        sampling_mode = str(sampling_cfg.get("mode", "seeded"))
        sample_seed_base: Optional[int] = None
        anchor_ids: list = []
        eval_anchor_ids: list = []
        eval_episode_ids: list = []
        if final_test:
            final_plan = dict(final_test["final_test"])
            sample_seed_base = None
            anchor_ids = []
            eval_anchor_ids = []
            eval_episode_ids = []
            seed_info = {
                "base_seed": int(final_plan["base_seed"]),
                "domain": domain,
                "subset": subset,
                "anchor_ids": [],
                "eval_episode_ids": [],
                "eval_episodes_per_task": 0,
                "episode_tasks": list(final_plan["tasks"]),
                "final_episode_kind": str(final_plan["kind"]),
                "final_episode_rule": str(final_plan["rule"]),
                "final_episode_ids": list(final_plan["episode_ids"]),
                "final_episodes_per_task": int(final_plan["episodes_per_task"]),
            }
            seed_path = os.path.join(output_dir, "ckpt", "sample_seed.json")
            os.makedirs(os.path.dirname(seed_path), exist_ok=True)
            with open(seed_path, "x", encoding="utf-8") as stream:
                json.dump(seed_info, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            _log_event(output_dir, {
                "type": "final_test_plan_frozen",
                "base_seed": seed_info["base_seed"],
                "kind": seed_info["final_episode_kind"],
                "episodes_per_task": seed_info["final_episodes_per_task"],
                "episode_count": len(seed_info["final_episode_ids"]),
                "episode_ids": list(seed_info["final_episode_ids"]),
                "evolution_feedback": False,
            })
        elif sampling_mode == "seeded":
            # A FIXED base seed makes every ARM of an ablation matrix sample the
            # SAME questions (pairing / fairness); 0/absent keeps the old
            # random-per-run behaviour (default, no behaviour change).
            fixed_seed = int(sampling_cfg.get("base_seed") or 0)
            seed_info = task_execution.ensure_sampling_seed(
                output_dir, domain, subset, repo_root, int(num_samples),
                anchor_k=int(sampling_cfg.get("anchor_k", 2)),
                base_seed=fixed_seed or None,
                # The evaluation anchor core is drawn from the held-out eval
                # subset and is NOT capped by num_samples // 2 (select_samples'
                # anchoring rule does not apply: the evaluation set is entirely
                # fixed, never mixed with a fresh draw).
                eval_subset=eval_subset or None,
                eval_anchor_k=eval_anchor_k,
                # Episode domains: freeze the fixed-root evaluation's episode set
                # (EVAL_KIND) alongside the main-line anchors. 0 = disabled.
                eval_episodes_per_task=int(eval_episodes_per_task or 0),
            )
            sample_seed_base = int(seed_info["base_seed"])
            anchor_ids = list(seed_info.get("anchor_ids") or [])
            eval_anchor_ids = list(seed_info.get("eval_anchor_ids") or [])
            eval_episode_ids = list(seed_info.get("eval_episode_ids") or [])
            _log_event(output_dir, {"type": "sampling_seed_ready",
                                    "mode": "seeded",
                                    "base_seed": sample_seed_base,
                                    "fixed_by_config": bool(fixed_seed),
                                    "anchor_ids": anchor_ids,
                                    "anchor_alloc": seed_info.get("anchor_alloc") or {},
                                    "eval_subset": seed_info.get("eval_subset"),
                                    "eval_anchor_k": seed_info.get("eval_anchor_k"),
                                    "eval_anchor_ids": eval_anchor_ids,
                                    "eval_anchor_alloc": seed_info.get("eval_anchor_alloc") or {},
                                    "eval_episodes_per_task": seed_info.get(
                                        "eval_episodes_per_task") or 0,
                                    "eval_episode_ids": eval_episode_ids})
        else:
            _log_event(output_dir, {"type": "sampling_seed_ready",
                                    "mode": sampling_mode})

        # Reserve candidate and parent launches once the fixed eval plans are known.
        from gan.framework.challenge_questions import authorable
        paired_val = bool(cfg.get("challenge.enabled", False) and (
            (domain == "imo_proof" and eval_anchor_ids)
            or (eval_episode_ids and authorable(domain, domain_cfg)[0])))
        noop_repeats = (int((cfg.get("challenge") or {})
                            .get("pilot_noop_repeats", 0) or 0)
                        if paired_val else 0)
        I_max, eval_rounds, task_launch_budget = _launch_budget(
            cfg, inner, paired_val=paired_val,
            noop_repeats=noop_repeats,
            challenge_adjudication=(
                domain == "imo_proof"
                and bool((cfg.get("challenge") or {}).get("enabled", False))),
        )

        start = (int(newest["index"]) + 1) if (resume and newest) else 1
        _driver_t0 = time.time()
        # Arm identity rides the RUN, not just the directory name: a folder
        # called "B1" is not evidence of which switches were active. Only
        # NON-DEFAULT ablation values are recorded (the table is mostly
        # False/"parent"), and B1 lives outside ablation.* -- so it is folded
        # in explicitly. `cfg_overrides` is dumped verbatim, which makes a
        # `--set`/`--ablation` experiment reproducible from events.jsonl alone.
        _ablation_active = {
            k: v for k, v in (cfg.get("ablation") or {}).items()
            if v not in (False, None, "", "parent")
        }
        if bool(cfg.get("source_access.deny_deep", False)):
            _ablation_active["deny_deep"] = True
        # EFFECTIVE regime. When a switch is no longer pinned per arm (the ablation
        # driver stopped forcing --set outer_select.enabled), cfg_overrides no
        # longer proves which outer-level regime a run used. Record the resolved
        # values here so every arm stays auditable from events.jsonl alone.
        _effective = {
            "outer_select.enabled": bool(cfg.get("outer_select.enabled", False)),
            "mome.cold_start_min": int(cfg.get("mome.cold_start_min", 10)),
            "mome.novelty_k": int(cfg.get("mome.novelty_k", 5)),
            "eval.eval_samples": int(cfg.get("eval.eval_samples", 3)),
            # Which question set the fixed-root evaluation runs on -- the
            # collector's regime guard must see a change here, because it makes
            # scores measured on a different exam incomparable.
            "eval.subset": eval_subset,
            "eval.anchor_k": eval_anchor_k,
            "eval.episodes_per_task": int(eval_episodes_per_task or 0),
            # Main-line anchor core size. It decides the resolution of the R4
            # stagnation metric (anchor correct-count), so a change here makes
            # two runs' inner-loop stopping behaviour incomparable -- the regime
            # guard must see it.
            "sampling.anchor_k": int((cfg.get("sampling") or {}).get("anchor_k", 0) or 0),
            "challenge.enabled": bool(cfg.get("challenge.enabled", False)),
            "challenge.val_feedback": bool(cfg.get("challenge.val_feedback", True)),
            "challenge.pilot_noop_repeats": int(
                cfg.get("challenge.pilot_noop_repeats", 0) or 0),
            "challenge.fitness.enabled": bool(
                cfg.get("challenge.fitness.enabled", False)),
            "challenge.fitness.min_supported": int(
                cfg.get("challenge.fitness.min_supported", 30)),
            "challenge.fitness.min_determinate_rate": float(
                cfg.get("challenge.fitness.min_determinate_rate", 0.8)),
            # Parent-selection policy. ``lcb`` (confidence set) and ``ucb``
            # (legacy additive bonus) explore different lineages from the same
            # tree, so two runs that differ here are NOT comparable -- the
            # collector's regime guard must see it. ``lcb_delta`` changes the
            # width of the confidence set, i.e. how much exploration happens.
            "tree.selection": str(cfg.get("tree.selection", "lcb")),
            "tree.lcb_delta": float(cfg.get("tree.lcb_delta", 0.0)),
            # Resolve exactly like _launch_budget: --inner OVERRIDES the yaml value
            # inside the worker, so recording the yaml 2 while the worker runs 3
            # would make the audit trail (and the collector's regime guard) lie
            # about how many inner generations the run actually did.
            "loop.inner_max": (int(inner) if inner is not None
                               else int(cfg.get("loop.inner_max", 3))),
        }
        _log_event(output_dir, {"type": "driver_start", "code_root": code_root,
                                "outer_generations": G,
                                "domain": domain,
                                "domains": list(domains),
                                "resume": resume, "force": force,
                                "latest_completed_outer": (newest["index"] if newest else None),
                                "start_outer": start,
                                # Recorded so a slow run is diagnosable after the
                                # fact: the prefix's filesystem multiplies every
                                # sandboxed child's startup cost.
                                "python_prefix": python_prefix,
                                "python_prefix_slow_fs": slow_prefix_note,
                                "ablation": _ablation_active,
                                "cfg_overrides": cfg_overrides or {},
                                "effective": _effective,
                                "task_launch_budget": int(task_launch_budget),
                                "num_samples": num_samples,
                                "subset": subset,
                                # Both per-launch budgets are records, not
                                # derivations: a domain-shaped budget (balrog's
                                # episode x step fan-out) must be checkable
                                # afterwards without re-deriving the formula.
                                "harness_timeout_s": int(harness_timeout),
                                "task_llm_max_calls": task_execution.task_llm_call_budget(
                                    domain_cfg, int(questions_per_run),
                                    task_llm_calls_per_question)})

        if resume:
            if start > G:
                _log_event(output_dir, {"type": "resume_complete",
                                        "latest_completed_outer": newest["index"],
                                        "outer_generations": G})
                print(f"Nothing to resume: outer {newest['index']} is the newest snapshot; "
                      f"outer_generations={G} already covered.")
                return code_root
            payload = ckpt_mod.load_checkpoint(output_dir, "outer") or {}
            commit = (payload.get("code") or {}).get("commit")
            if commit:
                from gan.framework import code_repo
                checkout_target = roots.task if layout == "split" else code_root
                current = code_repo.current_commit(checkout_target)
                if current != commit:
                    code_repo.checkout(checkout_target, commit)
                    if layout == "split":
                        from gan.framework.compose import build_composed_view
                        build_composed_view(roots.base, roots.task, roots.roles, code_root)
                    _log_event(output_dir, {"type": "code_state_restored",
                                            "from": current, "to": commit})
                # Role code: restore the roles repo to the checkpointed tip.
                # Without it a split resume pairs the checkpointed design /
                # supernode with NEWER role code — the very mismatch the
                # outer-select pair restore exists to prevent (docs/20 §8.7.9).
                if layout == "split":
                    rep = _restore_roles_commit(output_dir, roots, code_root,
                                                payload.get("code") or {})
                    if rep.get("restored"):
                        _log_event(output_dir, {"type": "code_roles_restored",
                                                "from": rep.get("from"),
                                                "to": rep.get("to")})
                    elif rep.get("reason") == "failed":
                        _log_event(output_dir, {
                            "type": "code_roles_restore_failed",
                            "checkpoint": rep.get("to"), "head": rep.get("from"),
                            "error": rep.get("error"),
                            "hint": "continuing on the roles repo HEAD; role code may "
                                    "not match the checkpoint (docs/20 §8.7.9)"})
            else:
                _log_event(output_dir, {"type": "code_layer_absent",
                                        "hint": "checkpoint predates the code layer"})

        if preflight:
            from gan.framework import preflight as preflight_mod
            results = preflight_mod.preflight(["gan.task", "gan.planner", "gan.evaluator"])
            _log_event(output_dir, {"type": "preflight", "results": results})
            if not preflight_mod.all_ok(results):
                raise RuntimeError(f"model preflight failed: {results}")

        proxy.start()
        cost_since = 0.0  # llm_call timestamp watermark for per-outer deltas
        if final_test:
            from gan.framework import incumbent as incumbent_mod
            from gan.framework.ledger import open_run
            from gan.framework.task_runner import DomainTaskRunner

            outer = 1
            registered = False
            genid = "final_outer1_s1"
            final_plan = final_test["final_test"]
            try:
                task_broker.register_outer(outer, 1)
                registered = True
                task_broker.activate_outer(outer, os.getpid())
                os.environ["GAN_TASK_BROKER_UNIX"] = task_broker_socket
                os.environ["GAN_TASK_BROKER_OUTER"] = str(outer)
                rebuild_view = None
                task_repo = None
                if layout == "split":
                    task_repo = roots.task

                    def rebuild_view() -> None:
                        from gan.framework.compose import build_composed_view
                        build_composed_view(roots.base, roots.task, roots.roles,
                                            code_root)

                runner = DomainTaskRunner(
                    repo_root=repo_root,
                    output_dir=output_dir,
                    domain=domain,
                    subset=subset,
                    num_samples=int(final_plan["episodes_per_task"]),
                    default_model=models["task"],
                    code_root=code_root,
                    task_repo=task_repo,
                    rebuild_view=rebuild_view,
                    sample_seed_base=None,
                    anchor_ids=[],
                    fixed_episode_ids=list(final_plan["episode_ids"]),
                    fixed_episodes_per_task=int(final_plan["episodes_per_task"]),
                    token_budget_per_gen=cfg.get("cost.token_budget_per_gen"),
                    ledger_writer=open_run(output_dir),
                )
                _log_event(output_dir, {
                    "type": "final_test_started",
                    "selected_outer": (final_test.get("selection") or {}).get(
                        "selected_outer"),
                    "episode_count": len(final_plan["episode_ids"]),
                    "episodes_per_task": int(final_plan["episodes_per_task"]),
                    "episode_ids": list(final_plan["episode_ids"]),
                    "evolution_feedback": False,
                })
                node = runner(
                    plan={"config": dict(final_test["selected"]["designs"]["task"]),
                          "records": []},
                    parent=None, genid=genid, base=None,
                )
                report_path = os.path.join(paths.runs_dir(output_dir, genid),
                                           "report.json")
                reported_ids = []
                if os.path.isfile(report_path):
                    with open(report_path, "r", encoding="utf-8") as stream:
                        _final_report = json.load(stream)
                    reported_ids = [str(value) for value in
                                    ((_final_report.get("question_points") or {}).keys())]
                expected_ids = [str(value) for value in final_plan["episode_ids"]]
                episode_set_complete = (
                    len(reported_ids) == len(expected_ids)
                    and set(reported_ids) == set(expected_ids))
                final_status = (
                    "failed" if node.value.score is None else
                    "complete" if episode_set_complete else "incomplete")
                result = {
                    "version": 1,
                    "status": final_status,
                    "domain": domain,
                    "score": node.value.score,
                    "score_status": node.value.score_status,
                    "report_summary": (node.meta or {}).get("report_summary"),
                    "report_path": os.path.relpath(report_path, output_dir),
                    "selected_outer": (final_test.get("selection") or {}).get(
                        "selected_outer"),
                    "evolution_run": final_test.get("evolution_run"),
                    "code_commits": dict(final_test["selected"]["code_commits"]),
                    "episode_plan": {
                        "base_seed": int(final_plan["base_seed"]),
                        "kind": str(final_plan["kind"]),
                        "tasks": list(final_plan["tasks"]),
                        "episodes_per_task": int(final_plan["episodes_per_task"]),
                        "episode_ids": list(final_plan["episode_ids"]),
                    },
                    "evolution_feedback": False,
                }
                incumbent_mod.write_json_atomic(
                    os.path.join(output_dir, "final_test_result.json"), result)
                _log_event(output_dir, {
                    "type": ("final_test_completed" if final_status == "complete" else
                             "final_test_failed" if final_status == "failed" else
                             "final_test_incomplete"),
                    "score": node.value.score,
                    "score_status": node.value.score_status,
                    "report_path": result["report_path"],
                    "expected_episode_count": len(expected_ids),
                    "reported_episode_count": len(reported_ids),
                    "missing_episode_ids": sorted(set(expected_ids) - set(reported_ids)),
                    "unexpected_episode_ids": sorted(set(reported_ids) - set(expected_ids)),
                    "evolution_feedback": False,
                })
                _cost_rollup(output_dir, label="final_test", since_ts=cost_since)
                if final_status != "complete":
                    raise RuntimeError(
                        f"final test ended with status={final_status}; inspect "
                        "final_test_result.json and logs/events.jsonl")
                _log_event(output_dir, {
                    "type": "driver_done", "code_root": code_root,
                    "duration_s": round(time.time() - _driver_t0, 1),
                    "final_test_only": True,
                })
                return code_root
            finally:
                if registered:
                    task_broker.release_outer(outer)

        for outer in range(start, G + 1):
            role_proxy_tokens = {
                "planner": {
                    seat: proxy.issue_scope(
                        "planner", str(outer), models["planner"], seat=seat,
                        peer_uid=int(role_accounts["planner"]["uid"]))
                    for seat in ("plan", "self_improve")
                },
                "evaluator": {
                    seat: proxy.issue_scope(
                        "evaluator", str(outer), models["evaluator"], seat=seat,
                        peer_uid=int(role_accounts["evaluator"]["uid"]))
                    for seat in ("evaluate", "self_improve")
                },
            }
            # Fixed-root evaluation (docs/14 §5.5) needs a SECOND planner
            # instance per outer: the loop builds ``outer_<N>_eval``. Give the
            # planner's plan seat a second proxy token; the role broker registers
            # it as a separate launchable scope (outer_<N>_eval).
            #
            # Its AUDIT scope must carry the instance too (docs/19 §12.68): the
            # eval seat writes its trajectory under ``trajectory/outer_<N>_eval``
            # while a plain ``str(outer)`` scope filed every one of its
            # ``llm_call`` rows under the MAIN outer's key — so
            # ``cost_ledger.reconcile`` saw audit-only tokens and reported a
            # permanent mismatch of exactly the eval seat's usage (measured
            # 2026-11-09 R2: delta 100,743 = the eval plan seat's 6 calls).
            role_proxy_tokens["planner"]["plan"] = [
                role_proxy_tokens["planner"]["plan"],
                proxy.issue_scope(
                    "planner", f"{outer}_eval", models["planner"], seat="plan",
                    peer_uid=int(role_accounts["planner"]["uid"])),
            ]
            role_broker.register_outer(outer, role_proxy_tokens)
            proc = None
            try:
                task_broker.register_outer(outer, task_launch_budget)
                cmd = [
                    python_executable, "-m", "gan.outer_worker",
                    "--repo_root", repo_root, "--output_dir", output_dir,
                    "--outer", str(outer), "--domains", domain,
                    "--subset", subset, "--num_samples", str(num_samples),
                ]
                if sample_seed_base is not None:
                    cmd.extend(["--sample-seed-base", str(sample_seed_base)])
                    if anchor_ids:
                        cmd.extend(["--anchor-ids", ",".join(anchor_ids)])
                    if eval_anchor_ids:
                        cmd.extend(["--eval-anchor-ids", ",".join(eval_anchor_ids)])
                    if eval_episode_ids:
                        cmd.extend(["--eval-episode-ids", ",".join(eval_episode_ids)])
                        cmd.extend(["--eval-episodes-per-task",
                                    str(int(eval_episodes_per_task))])
                # Overrides must reach the per-outer worker: it rebuilds its own
                # loop config from loop.yaml + these overrides. Forwarding ONLY
                # `ablation` silently reverted every other section (outer_select.*,
                # fitness.*, mome.*, eval.*) to loop.yaml on the worker side —
                # observed as `--set outer_select.enabled=false` being ignored
                # while the working-tree YAML said true.
                worker_overrides: Dict[str, Any] = deepcopy(cfg_overrides or {})
                loop_ov = worker_overrides.get("loop")
                if isinstance(loop_ov, dict):
                    # The worker gets these as explicit args; drop the duplicates.
                    loop_ov.pop("outer_generations", None)
                    loop_ov.pop("inner_max", None)
                    if not loop_ov:
                        worker_overrides.pop("loop", None)
                ab = cfg.get("ablation") or {}
                if ab:
                    worker_overrides["ablation"] = dict(ab)
                # B1 rides source_access.deny_deep (its only consumer), not ablation.
                worker_overrides.setdefault("source_access", {})["deny_deep"] = \
                    bool(cfg.get("source_access.deny_deep", False))
                # The worker re-loads loop.yaml, whose eval.subset default is
                # now the INHERIT sentinel ("" = read domains.yaml val_subset).
                # The worker cannot re-resolve (it already runs inside the
                # outer), so pin the DRIVER's resolved concrete name -- "" when
                # the evaluation is off -- so loop.py and the seed file always
                # agree (docs/15 §12.5, event eval_subset_resolved).
                worker_overrides.setdefault("eval", {})["subset"] = eval_subset
                # Same reasoning for the episode evaluation size: the worker
                # re-loads loop.yaml, so pin the driver's RESOLVED per-task count
                # (0 = off) to keep loop.py, the seed file and the broker in
                # agreement.
                worker_overrides.setdefault("eval", {})["episodes_per_task"] = \
                    int(eval_episodes_per_task or 0)
                if worker_overrides:
                    cmd.extend(["--cfg-overrides", json.dumps(worker_overrides)])
                if inner is not None:
                    cmd.extend(["--inner", str(inner)])
                if resume:
                    cmd += ["--resume-boundary", "outer"]
                env = _outer_env(
                    os.environ, task_broker_socket=task_broker_socket,
                    outer=outer,
                    role_broker_socket=role_broker_socket,
                    role_accounts=role_accounts,
                    code_root=code_root,
                )
                proc = subprocess.Popen(
                    _outer_worker_command(
                        cmd, repo_root, output_dir, code_root,
                        task_broker_socket=task_broker_socket,
                        role_broker_socket=role_broker_socket,
                        env_mask_file=env_mask_file,
                        sandbox_etc_dir=sandbox_etc_dir,
                    ),
                    cwd=code_root, env=env,
                )
                task_broker.activate_outer(outer, proc.pid)
                role_broker.activate_outer(outer, proc.pid)
                returncode = proc.wait()
            except BaseException:
                if proc is not None and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=5)
                raise
            finally:
                failed = sys.exc_info()[0] is not None
                release_errors = []
                try:
                    task_broker.release_outer(outer)
                except Exception as exc:
                    release_errors.append(f"task broker: {exc}")
                try:
                    role_broker.release_outer(outer)
                except Exception as exc:
                    release_errors.append(f"role broker: {exc}")
                if release_errors:
                    if not failed:
                        raise RuntimeError("; ".join(release_errors))
                    print(f"[WARN] privileged broker release failed: "
                          f"{'; '.join(release_errors)}")
            if returncode != 0:
                _log_event(output_dir, {"type": "outer_worker_failed", "outer": outer,
                                        "rc": returncode})
                _cost_rollup(output_dir, label=f"outer_{outer}_failed",
                             since_ts=cost_since)
                raise RuntimeError(f"outer worker failed at outer {outer} (rc={returncode})")
            # Role self-edits are applied+committed by the worker itself.
            cost_since = _cost_rollup(output_dir, label=f"outer_{outer}",
                                      since_ts=cost_since)
        _log_event(output_dir, {"type": "driver_done", "code_root": code_root,
                                "duration_s": round(time.time() - _driver_t0, 1)})
        _cost_rollup(output_dir, label="run", since_ts=0.0)  # full-run cumulative
        return code_root
    finally:
        # docs/19 §12.70: the BROKERS must shut down BEFORE the LLM proxy.
        # Closing the proxy first left `role_broker`/`task_broker` shutting down
        # their seats against a dead control socket, so every scoped-token
        # revocation raced the close and surfaced as
        # "[ERROR] role sandbox ACL reclaim failed: role proxy revoke failed:
        #  [Errno 104] Connection reset by peer" — a misleading message (the
        # ACLs HAD been reclaimed) that also marked the seat scope `failed`
        # (which refuses later launches). Shutdown order is now
        # brokers → proxy; each step is still independently attempted so a
        # failure in one can never skip the others.
        try:
            task_broker.close()
        finally:
            try:
                role_broker.close()
            finally:
                try:
                    proxy.close()
                finally:
                    shutil.rmtree(proxy_dir, ignore_errors=True)
