"""Planner/evaluator process boundary with a small JSON IPC protocol."""
from __future__ import annotations

import argparse
import contextlib
import dataclasses
import inspect
import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, Dict, List, Optional, TextIO

from gan.framework.access import SourceAccessDisabled


# Protocol revision 2: ``role_state`` carries the CM descriptor (``cm``).
# Both ends are spawned from the SAME code tree, so the bump only turns a
# stale/mismatched child into a loud protocol error instead of a vague
# "invalid role state".
# The additive token_budget state mirrors the parent's already-clamped stamp;
# old state without it is accepted as an unset soft budget.
_PROTOCOL_VERSION = 2
_MAX_MESSAGE_BYTES = 64 * 1024 * 1024
_ROLE_METHODS = {
    "planner": {"plan", "self_improve"},
    "evaluator": {"evaluate", "author_challenge", "self_improve"},
}
_BROKER_POSITION = {"plan": 6, "evaluate": 3, "author_challenge": 2, "self_improve": 1}
_METHOD_SEAT = {"plan": "plan", "evaluate": "evaluate", "author_challenge": "author",
                "self_improve": "self_improve"}
_MISSING = object()


class RoleProcessError(RuntimeError):
    """The role worker failed or violated its IPC contract."""


class RoleWorkerTimeout(RoleProcessError):
    """Seat-call inactivity watchdog fired (CM-03 L2-01): the worker child
    produced no frame for ``loop.role_inactivity_timeout_s`` and was torn
    down; the call converges through the seat's failure path
    (planner_failed/evaluator_failed/self_improve degraded). The NEXT invoke
    restarts the worker through the existing seat-switch path.

    Deliberately NOT a CM latch signal: after load-in-budget (docs/19
    §12.16) a CM module cannot hang the call, so a watchdog kill is almost
    certainly non-CM (tool deadlock, LLM relay stall, child bug) — auto-
    latching the assembly would mis-attribute and poison the evolution
    feedback (user-confirmed decision)."""


class _InvokeWatchdog:
    """Inactivity monitor for ONE seat call (CM-03 L2-01).

    No total wall clock: the child sends frames continuously while it works
    (events, broker replies), so "no frame for N seconds" is the honest
    no-progress signal — long but legitimate LLM/tool waits keep touching
    it. On expiry the monitor SHUTS DOWN the channel socket, which unblocks
    the pending buffered read; ``_invoke`` converts that into
    :class:`RoleWorkerTimeout` and the existing unhealthy-worker teardown
    stops the process. Monitor-side only: it never mutates role state."""

    def __init__(self, proxy: "RoleProcess", seat: str, method: str,
                 call_id: int, timeout_s: Optional[float],
                 cm_assembly_stem: Optional[str]) -> None:
        self._proxy = proxy
        self._seat = seat
        self._method = method
        self._call_id = call_id
        self._timeout = (float(timeout_s)
                         if timeout_s and float(timeout_s) > 0 else None)
        self._cm_assembly_stem = cm_assembly_stem
        # GIL-atomic attribute: the monitor only reads it, the reader thread
        # only overwrites it — no lock needed for a monotonic timestamp.
        self._last = time.monotonic()
        self._stop = threading.Event()
        self._fired = False
        self._thread: Optional[threading.Thread] = None
        # P (docs/19 §12.57): the type of the last frame received. A kill is
        # otherwise undiagnosable — "900s idle" does not say whether the child
        # was inside an LLM call, a tool, or nothing at all.
        self.last_frame: Optional[str] = None

    @property
    def fired(self) -> bool:
        return self._fired

    def touch(self, frame: Optional[str] = None) -> None:
        self._last = time.monotonic()
        if frame:
            self.last_frame = frame

    def start(self) -> None:
        if self._timeout is None or self._proxy._socket is None:
            return
        self._thread = threading.Thread(
            target=self._run, name="role-inactivity-watchdog", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(1.0):
            idle = time.monotonic() - self._last
            if idle < self._timeout:
                continue
            self._fired = True
            self._proxy._log_worker_event(
                "role_session_timeout", seat=self._seat,
                method=self._method, call_id=self._call_id,
                idle_s=round(idle, 1), timeout_s=self._timeout,
                # P (§12.57): which frame type was last seen — the one hint
                # that separates "stuck in a tool" from "stuck in an LLM call"
                # from "never got going".
                last_frame=self.last_frame,
                # diagnosis only (user decision: NO auto-latch from a kill)
                cm_assembly_stem=self._cm_assembly_stem,
                action="channel_closed_worker_stopped")
            # Unblock the pending buffered read: shutdown() unblocks a
            # blocked recv even while makefile io_refs are held (plain
            # close() would not). The process teardown then happens on
            # _invoke's unhealthy-worker path.
            sock = self._proxy._socket
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            return

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


def _json_bytes(value: Any) -> bytes:
    try:
        raw = json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise RoleProcessError(f"role IPC value is not strict JSON: {exc}") from exc
    if len(raw) > _MAX_MESSAGE_BYTES:
        raise RoleProcessError(
            f"role IPC message exceeds {_MAX_MESSAGE_BYTES} bytes"
        )
    return raw


def _write_message(stream: TextIO, value: Dict[str, Any]) -> None:
    stream.write(_json_bytes(value).decode("utf-8") + "\n")
    stream.flush()


def _read_message(stream: TextIO) -> Dict[str, Any]:
    line = stream.readline(_MAX_MESSAGE_BYTES + 2)
    if not line:
        raise EOFError("role IPC peer closed the channel")
    if len(line.encode("utf-8")) > _MAX_MESSAGE_BYTES + 1 or not line.endswith("\n"):
        raise RoleProcessError("role IPC message is oversized or unterminated")
    try:
        value = json.loads(line)
    except json.JSONDecodeError as exc:
        raise RoleProcessError(f"invalid role IPC JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise RoleProcessError("role IPC envelope must be an object")
    return value


def _exact_keys(value: Dict[str, Any], expected: set[str], label: str) -> None:
    if set(value) != expected:
        raise RoleProcessError(
            f"invalid {label} fields: expected {sorted(expected)}, got {sorted(value)}"
        )


def _purge_dir_fd(fd: int, skipped: Optional[List[str]] = None,
                  *, prefix: str = "") -> None:
    """Best-effort recursive delete INSIDE one directory fd. Never raises.

    WHY IT MUST NOT RAISE (measured 2026-11-22, 3-outer run): this runs in the
    role worker's ``finally``, so an exception here REPLACED the method's real
    result and the generation was voided as ``planner_failed``. The trigger was
    an unopenable subdirectory (``gan/components/task/cm``, mode 0700, created
    under the driver's umask) -- a CLEAN-UP problem destroyed work that had
    already succeeded, in 2 of 9 generations.

    So every step is individually guarded and the failures are COLLECTED, not
    raised: an entry that cannot be removed is left in place and reported by the
    caller. Deleting less than everything is always better than voiding a round.
    """
    grabbed = skipped if skipped is not None else []
    try:
        names = os.listdir(fd)
    except OSError as exc:
        grabbed.append(f"{prefix or '.'}: listdir: {exc}")
        return
    for name in names:
        rel = f"{prefix}/{name}" if prefix else str(name)
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError as exc:
            grabbed.append(f"{rel}: stat: {exc}")
            continue
        if stat.S_ISDIR(info.st_mode):
            child = None
            try:
                child = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=fd,
                )
            except OSError as exc:
                grabbed.append(f"{rel}: open: {exc}")
                continue
            try:
                _purge_dir_fd(child, grabbed, prefix=rel)
            finally:
                try:
                    os.close(child)
                except OSError:
                    pass
            try:
                os.rmdir(name, dir_fd=fd)
            except OSError as exc:
                grabbed.append(f"{rel}: rmdir: {exc}")
        else:
            try:
                os.unlink(name, dir_fd=fd)
            except OSError as exc:
                grabbed.append(f"{rel}: unlink: {exc}")


def _purge_role_workspace(output_dir: str, role: str, instance: str) -> List[str]:
    """Clear one seat's workspace; returns the entries left behind (never raises).

    The caller invokes this from a ``finally`` while a result is being returned,
    so this function's ONLY job on the failure path is to say what it could not
    remove. The report goes to stderr (the arm log) because a sandboxed worker
    has no write path to ``logs/events.jsonl`` -- the trajectory write authority
    belongs to the parent (docs/19 §12.28).
    """
    skipped: List[str] = []
    root = os.path.join(output_dir, "workspaces", role, instance)
    try:
        if not os.path.exists(root):
            return skipped
        fd = os.open(
            root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
        try:
            _purge_dir_fd(fd, skipped)
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    except Exception as exc:  # noqa: BLE001 -- clean-up never sinks a result
        skipped.append(f"{root}: {type(exc).__name__}: {exc}")
    if skipped:
        head = "; ".join(skipped[:5])
        more = f" (+{len(skipped) - 5} more)" if len(skipped) > 5 else ""
        print(f"[purge] {role}/{instance}: {len(skipped)} entr(y/ies) left in place: "
              f"{head}{more}", file=sys.stderr)
    return skipped


def _dict_list(value: Any, label: str) -> None:
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise RoleProcessError(f"{label} must be a list of objects")


def _validated_role_state(state: Any) -> Dict[str, Any]:
    old = {"attempt_id", "tool_timeout_s", "cm"}
    if not isinstance(state, dict) or set(state) not in (old, old | {"token_budget"}):
        raise RoleProcessError("invalid role state")
    budget = state.get("token_budget")
    if budget is not None and (type(budget) is not int or budget <= 0):
        raise RoleProcessError("invalid role token budget")
    return dict(state, token_budget=budget)


def _validated_result(method: str, value: Any) -> Any:
    if not isinstance(value, dict):
        raise RoleProcessError(f"{method} result must be an object")
    if method == "author_challenge":
        _exact_keys(value, {"candidates", "truncated", "token_budget_exhausted"},
                    "author_challenge result")
        from gan.framework.imo_author_contract import validate_candidate
        _dict_list(value["candidates"], "author candidates")
        slots = []
        try:
            for candidate in value["candidates"]:
                row = validate_candidate(candidate)
                slots.append(row["slot"])
        except ValueError as exc:
            raise RoleProcessError(str(exc)) from exc
        if ((not slots and not (value["truncated"] or value["token_budget_exhausted"]))
                or len(set(slots)) != len(slots)):
            raise RoleProcessError("author candidate slots must be non-empty and unique")
        for field in ("truncated", "token_budget_exhausted"):
            if type(value[field]) is not bool:
                raise RoleProcessError(f"author {field} must be a boolean")
        return value
    if method == "evaluate":
        fields = {
            "predicted_score", "issues", "fix_verdicts", "penalties",
            "eval_point_results", "weaknesses", "token_budget_exhausted",
            "truncated",
        }
        challenge_fields = fields | {"challenges"}
        if set(value) == fields:
            value = dict(value)
            value["challenges"] = []
        elif set(value) != challenge_fields:
            _exact_keys(value, challenge_fields, "evaluate result")
        score = value["predicted_score"]
        if score is not None and (isinstance(score, bool) or not isinstance(score, (int, float))):
            raise RoleProcessError("evaluate predicted_score must be numeric or null")
        _dict_list(value["issues"], "evaluate issues")
        _dict_list(value["fix_verdicts"], "evaluate fix_verdicts")
        _dict_list(value["eval_point_results"], "evaluate eval_point_results")
        _dict_list(value["challenges"], "evaluate challenges")
        if not isinstance(value["penalties"], dict):
            raise RoleProcessError("evaluate penalties must be an object")
        if (not isinstance(value["weaknesses"], list)
                or not all(isinstance(v, str) for v in value["weaknesses"])):
            raise RoleProcessError("evaluate weaknesses must be a list of strings")
        from gan.framework.context import EvalContext
        return EvalContext(**value)

    if method == "plan":
        fields = {
            "records", "responses", "config", "patch", "patch_proposed",
            "patch_rejection", "attempts", "truncated", "budget_exhausted",
            "token_budget_exhausted", "deep_probe_required",
            "deep_probe_patch_proposed", "challenge_responses",
            "challenge_response_retry",
        }
        deep_fields = {"deep_probe_required", "deep_probe_patch_proposed"}
        challenge_fields = {"challenge_responses", "challenge_response_retry"}
        legacy_fields = fields - deep_fields - challenge_fields
        deep_legacy_fields = fields - challenge_fields
        challenge_legacy_fields = fields - deep_fields
        outer_supernode_fields = fields - {"challenge_response_retry"}
        if set(value) in (
                legacy_fields, deep_legacy_fields, challenge_legacy_fields,
                outer_supernode_fields):
            value = dict(value)
            value.update({name: False for name in deep_fields
                          if name not in value})
            value.setdefault("challenge_responses", [])
            value.setdefault("challenge_response_retry", False)
        else:
            _exact_keys(value, fields, "plan result")
        _dict_list(value["records"], "plan records")
        _dict_list(value["responses"], "plan responses")
        _dict_list(value["challenge_responses"], "plan challenge_responses")
        if not isinstance(value["config"], dict):
            raise RoleProcessError("plan config must be an object")
    else:
        fields = {
            "records", "self_design", "patch", "patch_proposed",
            "patch_rejection", "attempts", "truncated", "budget_exhausted",
            "token_budget_exhausted",
        }
        _exact_keys(value, fields, "self_improve result")
        _dict_list(value["records"], "self_improve records")
        if not isinstance(value["self_design"], str):
            raise RoleProcessError("self_improve self_design must be a string")

    for field in ("patch", "patch_proposed"):
        if not isinstance(value[field], str):
            raise RoleProcessError(f"{method} {field} must be a string")
    if value["patch_rejection"] is not None and not isinstance(value["patch_rejection"], str):
        raise RoleProcessError(f"{method} patch_rejection must be a string or null")
    if type(value["attempts"]) is not int:
        raise RoleProcessError(f"{method} attempts must be an integer")
    bool_fields = ("truncated", "budget_exhausted", "token_budget_exhausted")
    if method == "plan":
        bool_fields += ("deep_probe_required", "deep_probe_patch_proposed",
                        "challenge_response_retry")
    for field in bool_fields:
        if type(value[field]) is not bool:
            raise RoleProcessError(f"{method} {field} must be a boolean")
    return value


def _remote_exception(error: Dict[str, Any]) -> BaseException:
    _exact_keys(error, {"module", "name", "message"}, "remote error")
    module = error["module"]
    name = error["name"]
    message = error["message"]
    if not all(isinstance(v, str) for v in (module, name, message)):
        raise RoleProcessError("remote error fields must be strings")
    if module == "gan.framework.imo_author_contract" and name == "AuthorConstructionError":
        from gan.framework.imo_author_contract import AuthorConstructionError
        return AuthorConstructionError(message)
    if module == "gan.framework.code_repo" and name == "RepoIntegrityError":
        from gan.framework.code_repo import RepoIntegrityError
        return RepoIntegrityError(message)
    return RoleProcessError(f"role worker {name}: {message}")


def _raise_remote(error: Dict[str, Any]) -> None:
    raise _remote_exception(error)


class RoleProcess:
    """API-compatible proxy with one isolated worker per role seat."""

    # The CM session CANNOT cross this boundary as an object (it is consumed
    # mid-conversation inside the child and is not JSON), so the loop hands
    # this proxy a JSON DESCRIPTOR instead: clamped ``cm_*`` keys, the named
    # module STEMS and the seat's materializable trajectory list
    # (``gan.framework.cm_wiring``). The flag is how the loop tells a
    # cross-process seat from an in-process one (it must not import
    # role_process, which imports the roles).
    cm_crossing = True

    def __init__(
        self,
        role: str,
        model: str,
        output_dir: str,
        instance: Optional[str] = None,
        code_root: Optional[str] = None,
        attempt_id: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
        inactivity_timeout_s: Optional[float] = None,
        initial_seat: Optional[str] = None,
    ):
        if role not in _ROLE_METHODS:
            raise ValueError(f"unsupported role process: {role}")
        seat = (initial_seat if initial_seat is not None
                else "plan" if role == "planner" else "evaluate")
        if seat not in {_METHOD_SEAT[method] for method in _ROLE_METHODS[role]}:
            raise ValueError(f"unsupported initial seat for {role}: {seat}")
        self.role = role
        self.model = model
        self.output_dir = os.path.abspath(output_dir)
        self.instance = instance
        self.code_root = code_root
        self.attempt_id = attempt_id
        # Thinking-intensity knob (same models.yaml entry as ``model``);
        # threaded into the child via the init message -- never env.
        self.reasoning_effort = reasoning_effort
        # CM-03 L2-01: seat-call inactivity watchdog (loop.role_inactivity_
        # timeout_s; None/<=0 disables — in-process/test proxies never set
        # it). The ONLY outer bound on a hung seat call.
        self.inactivity_timeout_s = inactivity_timeout_s
        self.tool_timeout_s: Optional[int] = None
        # CM descriptor for the NEXT call (set by the loop per seat call) and
        # the CM summary the last call PUBLISHED (event channel). Both are
        # per-call state: ``_invoke`` snapshots the descriptor and clears both
        # before sending, so a stale value can never ride into a later call.
        self.cm_descriptor: Optional[dict] = None
        self.last_cm_summary: Optional[dict] = None
        self.assembly_report: Optional[dict] = None
        self.runtime: Optional[dict] = None
        self._call_id = 0
        self._lock = threading.Lock()
        self._closed = False
        # F5 P1/P2 (docs/19 §12.28): the seat's trajectory write authority is
        # GONE (role_broker no longer grants the dir); rows arrive as
        # ``traj_row`` protocol messages and land HERE, stamped with a
        # parent-owned hash chain. ``_traj_seat`` pins the one seat identity
        # this child may name (first row wins; the child knows its own seat
        # at bootstrap, the host learns it before the first call).
        from gan.framework.traj_chain import TrajChain
        self._traj_chain: "TrajChain" = TrajChain()
        self._traj_seat: "Optional[str]" = None
        self._process: Optional[subprocess.Popen[str]] = None
        self._socket: Optional[socket.socket] = None
        self._reader: Optional[TextIO] = None
        self._writer: Optional[TextIO] = None
        self._seat: Optional[str] = None
        try:
            self._start_worker(seat)
        except Exception:
            self.close()
            raise

    def _prepare_paths(self, seat: str) -> None:
        if not self.instance:
            return
        outer = self.instance.split("_", 1)[1]
        for path in (
            os.path.join(self.output_dir, "workspaces", self.role,
                         f"{self.instance}__{seat}"),
            os.path.join(self.output_dir, "toolsets", self.role, self.instance, seat),
            os.path.join(self.output_dir, "logs", "roles", self.role, self.instance, seat),
            os.path.join(self.output_dir, "trajectory", f"outer_{outer}", "roles",
                         self.role, seat),
            os.path.join(self.output_dir, "ckpt", "design", self.role),
        ):
            os.makedirs(path, exist_ok=True)

    def _start_worker(self, seat: str) -> None:
        self._stop_worker()
        # ② (docs/19 §12.65): the seat pin is a WORKER-lifetime fact, not a
        # host-lifetime one. One RoleProcess legitimately serves the role's
        # main seat and its self_improve seat in sequence; leaving the pin on
        # the first seat refused EVERY row of the second one — measured
        # 2026-11-09 R1: 36 `traj_row_refused{reason:"seat pin mismatch"}`, and
        # the two self-improve sessions' trajectory (session + llm_calls
        # sidecar) never landed at all, while the previous accepted round
        # (pre-F5, 2026-11-03) had 8 such files. Each seat switch starts a NEW
        # child, and that child may name exactly ONE seat — the guarantee is
        # unchanged; only the scope of the pin is corrected.
        self._traj_seat = None
        broker_socket = os.environ.get("GAN_ROLE_BROKER_UNIX", "").strip()
        if not broker_socket:
            raise RoleProcessError("role broker launch capability is required")
        self._prepare_paths(seat)
        if broker_socket:
            if not self.instance:
                raise RoleProcessError("role broker launch capability is missing")
            channel = None
            auth_reader = None
            for attempt in range(151):
                channel = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    channel.connect(broker_socket)
                    channel.sendall(_json_bytes({
                        "role": self.role, "seat": seat,
                        "instance": self.instance,
                    }) + b"\n")
                    auth_reader = channel.makefile(
                        "r", encoding="utf-8", errors="strict")
                    auth = _read_message(auth_reader)
                    if auth.get("ok"):
                        break
                    retry = auth.get("retry") is True
                    auth_reader.close()
                    auth_reader = None
                    channel.close()
                    channel = None
                    if retry and attempt < 150:
                        time.sleep(0.1)
                        continue
                    raise RoleProcessError(
                        f"role broker denied launch: {auth.get('error', 'invalid reply')}")
                except Exception:
                    if auth_reader is not None:
                        auth_reader.close()
                    if channel is not None:
                        channel.close()
                    raise
            if channel is None or auth_reader is None:
                raise RoleProcessError("role broker launch did not become active")
            self._socket = channel
            self._reader = auth_reader
            self._writer = channel.makefile("w", encoding="utf-8", errors="strict")
        self._seat = seat
        _write_message(self._writer, {
            "v": _PROTOCOL_VERSION, "type": "init", "role": self.role,
            "model": self.model, "output_dir": self.output_dir,
            "instance": self.instance, "code_root": self.code_root,
            "attempt_id": self.attempt_id,
            "reasoning_effort": self.reasoning_effort,
        })
        while True:
            reply = _read_message(self._reader)
            if reply.get("type") == "event":
                self._handle_event(reply)
                continue
            if reply.get("type") in ("traj_row", "traj_reset"):
                self._handle_traj_row(reply)
                continue
            if reply.get("type") == "error":
                _exact_keys(reply, {"v", "type", "error"}, "init error")
                _raise_remote(reply["error"])
            _exact_keys(reply, {"v", "type", "assembly_report", "runtime"}, "init reply")
            if reply["v"] != _PROTOCOL_VERSION or reply["type"] != "ready":
                raise RoleProcessError("unexpected role worker init reply")
            report = reply["assembly_report"]
            if report is not None and not isinstance(report, dict):
                raise RoleProcessError("assembly_report must be an object or null")
            runtime = reply["runtime"]
            if not isinstance(runtime, dict):
                raise RoleProcessError("role runtime report must be an object")
            expected_uid = os.environ.get(f"GAN_ROLE_{self.role.upper()}_UID")
            expected_gid = os.environ.get(f"GAN_ROLE_{self.role.upper()}_GID")
            if (
                not expected_uid or not expected_gid
                or runtime.get("euid") != int(expected_uid)
                or runtime.get("egid") != int(expected_gid)
                or runtime.get("no_new_privs") != "1"
                or str(runtime.get("cap_eff", "")).strip("0")
                or runtime.get("role") != self.role
                or runtime.get("seat") != seat
                or runtime.get("instance") != self.instance
            ):
                raise RoleProcessError(f"role runtime boundary is not active: {runtime}")
            self.assembly_report = report
            self.runtime = runtime
            return

    def _stop_worker(self) -> None:
        writer, process = self._writer, self._process
        if writer is not None:
            try:
                _write_message(writer, {"v": _PROTOCOL_VERSION, "type": "shutdown"})
            except (BrokenPipeError, OSError, RoleProcessError):
                pass
        for stream in (self._writer, self._reader):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                pass
        if process is not None and process.poll() is None:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=2)
        self._process = None
        self._socket = None
        self._reader = None
        self._writer = None
        self._seat = None

    def plan(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        if self.role != "planner":
            raise AttributeError("evaluate role has no plan method")
        return self._invoke("plan", args, kwargs)

    def evaluate(self, *args: Any, **kwargs: Any) -> Any:
        if self.role != "evaluator":
            raise AttributeError("planner role has no evaluate method")
        return self._invoke("evaluate", args, kwargs)

    def author_challenge(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        if self.role != "evaluator":
            raise AttributeError("planner role has no author_challenge method")
        return self._invoke("author_challenge", args, kwargs)

    def self_improve(self, *args: Any, **kwargs: Any) -> Dict[str, Any]:
        return self._invoke("self_improve", args, kwargs)

    def _invoke(self, method: str, args: tuple[Any, ...], kwargs: Dict[str, Any]) -> Any:
        if method not in _ROLE_METHODS[self.role]:
            raise AttributeError(f"{self.role} role has no {method} method")
        call_args = list(args)
        call_kwargs = dict(kwargs)
        broker = call_kwargs.pop("broker", _MISSING)
        broker_index = _BROKER_POSITION[method]
        if len(call_args) > broker_index:
            if broker is not _MISSING:
                raise TypeError("broker was supplied both positionally and by keyword")
            broker = call_args[broker_index]
            call_args[broker_index] = None
        elif broker is _MISSING:
            broker = None
        _json_bytes(call_args)
        _json_bytes(call_kwargs)
        with self._lock:
            if self._closed:
                raise RoleProcessError("role worker is not running")
            seat = _METHOD_SEAT[method]
            if self._seat != seat:
                restarting = self._seat is None and self._call_id > 0
                try:
                    self._start_worker(seat)
                except Exception as exc:
                    if restarting:
                        self._log_worker_event(
                            "role_worker_restart_denied", seat=seat,
                            detail=str(exc)[:300],
                        )
                    raise
                if restarting:
                    self._log_worker_event("role_worker_restart", seat=seat)
            if self._reader is None or self._writer is None:
                raise RoleProcessError("role worker channel is not running")
            # Snapshot per-call state NOW and clear it: a descriptor left over
            # from an earlier call would be executed against this call's
            # session, and a leftover summary would be attributed to it.
            cm_descriptor = self.cm_descriptor
            self.cm_descriptor = None
            self.last_cm_summary = None
            self._call_id += 1
            call_id = self._call_id
            session_node = f"{self.instance}__{seat}"
            session_started = False
            call_succeeded = False
            worker_healthy = False
            watchdog: Optional[_InvokeWatchdog] = None
            try:
                if broker is not None and hasattr(broker, "begin_session"):
                    broker.begin_session(self.role, session_node)
                    session_started = True
                if broker is not None and hasattr(broker, "set_trajectory_scope"):
                    scope_index = {"plan": 8, "evaluate": 7,
                                   "self_improve": 3}.get(method)
                    scope = None
                    if scope_index is not None and len(call_args) > scope_index:
                        scope = call_args[scope_index]
                    if scope is None:
                        scope = call_kwargs.get("trajectory_genids")
                    broker.set_trajectory_scope(
                        self.role, session_node,
                        scope if isinstance(scope, list) else [])
                _write_message(self._writer, {
                    "v": _PROTOCOL_VERSION,
                    "type": "call",
                    "id": call_id,
                    "method": method,
                    "args": call_args,
                    "kwargs": call_kwargs,
                    "has_broker": broker is not None,
                    "broker_info": ({"repo_root": broker.repo_root,
                                     "output_dir": broker.output_dir,
                                     "deny_deep": bool(getattr(broker, "deny_deep", False)),
                                     "deep_view_only": bool(getattr(broker, "deep_view_only", False)),
                                     "shallow_prompt_only": bool(getattr(broker, "shallow_prompt_only", False)),
                                     "disable_shallow": bool(getattr(broker, "disable_shallow", False)),
                                     "prompt_rewrite_min_similarity": float(
                                         getattr(broker, "prompt_rewrite_min_similarity", 0.0) or 0.0),
                                      "prompt_rewrite_min_survival": float(
                                          getattr(broker, "prompt_rewrite_min_survival", 0.0) or 0.0),
                                      "prompt_rewrite_max_growth": float(
                                          getattr(broker, "prompt_rewrite_max_growth", 0.0) or 0.0),
                                      # CHALLENGE config (docs/21): the authoring tools
                                      # gate on it, so it MUST cross the boundary -- an
                                      # unmirrored key reads as the safe default
                                      # (disabled) in the child and silently turns the
                                      # whole mechanism off.
                                      "challenge": (dict(broker.challenge)
                                                    if getattr(broker, "challenge", None) else None)}
                                    if broker is not None else None),
                    "role_state": {
                        "attempt_id": self.attempt_id,
                        "tool_timeout_s": self.tool_timeout_s,
                        "token_budget": getattr(self, "session_token_budget", None),
                        # CM session descriptor (protocol 2): the child builds
                        # the session in ITS name space from these clamped keys
                        # + stems. ``None`` = no seam for this call (identical
                        # to the in-process ``keys is None`` case).
                        "cm": cm_descriptor,
                    },
                })
                watchdog = _InvokeWatchdog(
                    self, seat, method, call_id, self.inactivity_timeout_s,
                    (cm_descriptor or {}).get("assembly_stem")
                    if isinstance(cm_descriptor, dict) else None)
                watchdog.start()
                while True:
                    try:
                        reply = _read_message(self._reader)
                    except EOFError as exc:
                        if watchdog.fired:
                            raise RoleWorkerTimeout(
                                f"role seat call {method!r} produced no frame "
                                f"for {self.inactivity_timeout_s}s; worker "
                                f"stopped (CM-03 watchdog)") from exc
                        code = self._process.poll() if self._process is not None else None
                        raise RoleProcessError(
                            f"role worker exited during {method} (exit={code})") from exc
                    except (OSError, ValueError) as exc:
                        # the watchdog's channel shutdown surfaces here on the
                        # buffered read; a NON-fired failure keeps the previous
                        # behavior (raw propagate)
                        if watchdog.fired:
                            raise RoleWorkerTimeout(
                                f"role seat call {method!r} hit the inactivity "
                                f"watchdog; worker stopped (CM-03)") from exc
                        raise
                    watchdog.touch(reply.get("type"))
                    if reply.get("type") == "event":
                        self._handle_event(reply)
                        continue
                    if reply.get("type") in ("traj_row", "traj_reset"):
                        self._handle_traj_row(reply)
                        continue
                    if reply.get("type") == "broker_call":
                        self._handle_broker_call(reply, call_id, method, broker)
                        continue
                    if reply.get("type") == "error":
                        _exact_keys(reply, {"v", "type", "id", "error"}, "call error")
                        if reply["id"] != call_id:
                            raise RoleProcessError("role IPC call id mismatch")
                        remote_error = _remote_exception(reply["error"])
                        worker_healthy = True
                        self._log_worker_event(
                            "role_worker_preserved", seat=seat, method=method,
                            error=type(remote_error).__name__,
                        )
                        raise remote_error
                    _exact_keys(
                        reply, {"v", "type", "id", "result", "assembly_report"},
                        "call reply",
                    )
                    if (reply["v"] != _PROTOCOL_VERSION or reply["type"] != "result"
                            or reply["id"] != call_id):
                        raise RoleProcessError("unexpected role worker call reply")
                    report = reply["assembly_report"]
                    if report is not None and not isinstance(report, dict):
                        raise RoleProcessError("assembly_report must be an object or null")
                    self.assembly_report = report
                    result = _validated_result(method, reply["result"])
                    call_succeeded = True
                    self._maybe_hygiene_restart(seat, method)
                    self._emit_traj_fingerprint()
                    return result
            finally:
                if watchdog is not None:
                    watchdog.stop()
                if not call_succeeded and not worker_healthy:
                    self._stop_worker()
                if session_started:
                    broker.end_session(self.role, session_node)

    def _maybe_hygiene_restart(self, seat: str, method: str) -> None:
        """CM-03 T2 (docs/19 §12.16): a session whose agent CM code hit the
        exec budget leaks its worker thread until the worker PROCESS dies
        (Python cannot kill threads), and module-SPAWNED threads never even
        pass through a budget. The result and summary are already in hand,
        so the hygiene restart is POST-DELIVERY: stop + start the seat
        worker, killing every thread it hosts. A restart failure never
        retro-affects the delivered call — the worker state resets and the
        NEXT invoke re-runs the restart through the seat-switch path (and
        fails the seat only if the relaunch itself fails:
        role_worker_restart_denied). Latch-bounded upstream (assembly and
        policy each latch on FIRST failure — docs/19 §12.17), so this fires
        at most a couple of times per seat segment."""
        summary = self.last_cm_summary
        if not isinstance(summary, dict):
            return
        try:
            # MEASURED, not predicted (docs/19 §12.30.3/N1): the timed-out
            # worker may still finish normally (band ② — the wait was
            # abandoned at T, the work completed after it); the live census
            # is the only signal that separates that from a real hang.
            # ``thread_leaks`` stays a reported historical fact (the event
            # fields below) and never triggers a restart by itself.
            leaked = (int(summary.get("thread_leaks_live") or 0) > 0
                      or int(summary.get("thread_leak_delta") or 0) > 0)
        except (TypeError, ValueError):
            return
        if not leaked:
            return
        self._log_worker_event(
            "role_worker_restart", seat=seat, method=method,
            reason="cm_thread_leak",
            thread_leaks=summary.get("thread_leaks"),
            thread_leak_delta=summary.get("thread_leak_delta"),
            # WHO (docs/19 §12.67): the restart event must carry the names, or
            # the hygiene restart stays a number nobody can act on.
            thread_leak_names=summary.get("thread_leak_names"))
        try:
            self._stop_worker()
            self._start_worker(seat)
        except Exception as exc:  # noqa: BLE001 -- the delivered result stands
            self._log_worker_event("role_worker_restart_denied", seat=seat,
                                   reason="cm_thread_leak",
                                   detail=str(exc)[:300])

    def _handle_traj_row(self, request: Dict[str, Any]) -> None:
        """Parent-side sink for the seat's trajectory rows (F5 P1/P2,
        docs/19 §12.28). The child forwards every trajectory-root append
        (main stream + llm_calls sidecar) and every reset; THIS process is
        the only writer. Structural validation: rel must be a relative,
        non-escaping path under ``trajectory/outer_*/roles/<role>/<seat>/``
        with THIS host's role, a pinned seat, and no ``..``."""
        from utils import trajectory_log
        from gan.framework.traj_chain import TrajChain
        want = {"traj_row": {"v", "type", "rel", "traj_record"},
                "traj_reset": {"v", "type", "rel"}}.get(request.get("type"))
        if want is None:
            self._log_worker_event("traj_row_refused", reason="unknown type")
            return
        try:
            _exact_keys(request, want, "traj message")
        except Exception:
            self._log_worker_event("traj_row_refused", reason="bad shape")
            return
        rel = request.get("rel")
        parts = rel.split(os.sep) if isinstance(rel, str) else []
        seat = parts[4] if len(parts) > 4 else None
        if (request.get("v") != _PROTOCOL_VERSION or len(parts) < 6 or not parts
                or os.path.isabs(rel) or ".." in parts
                or parts[0] != "trajectory" or not parts[1].startswith("outer_")
                or parts[2] != "roles" or parts[3] != self.role
                or not seat or seat.startswith("outer_")):
            self._log_worker_event("traj_row_refused", rel=str(rel)[:120],
                                   reason="structurally invalid")
            return
        if self._traj_seat is None:
            self._traj_seat = seat
        elif seat != self._traj_seat:
            self._log_worker_event("traj_row_refused", rel=rel[:120],
                                   reason="seat pin mismatch")
            return
        if self._seat is not None and self._seat != seat:
            self._log_worker_event("traj_row_refused", rel=rel[:120],
                                   reason="call seat mismatch")
            return
        base = os.path.join(self.output_dir, rel)
        if request["type"] == "traj_reset":
            trajectory_log.reset(base)
            self._traj_chain = TrajChain()
            return
        record = request.get("traj_record")
        if not isinstance(record, dict):
            self._log_worker_event("traj_row_refused", rel=rel[:120],
                                   reason="record must be an object")
            return
        trajectory_log.append(base, self._traj_chain.stamp(base, record))

    def _emit_traj_fingerprint(self) -> None:
        """One chain-head checkpoint event per call (the last one of a
        launch is the session fingerprint; auditable + replayable without
        touching the frozen role result contracts)."""
        for base, (seq, head) in sorted(self._traj_chain.state().items()):
            if seq <= 0:
                continue
            self._log_worker_event(
                "traj_chain_fingerprint", file=os.path.relpath(
                    base, self.output_dir), seq=seq, head=head,
                seat=self._traj_seat)

    def _log_worker_event(self, event_type: str, **fields: Any) -> None:
        try:
            from gan.framework import paths
            from utils import trajectory_log
            trajectory_log.append(paths.events_path(self.output_dir), {
                "type": event_type,
                "role": self.role,
                "instance": self.instance,
                **fields,
            })
        except Exception:
            pass

    def _handle_event(self, request: Dict[str, Any]) -> None:
        _exact_keys(request, {"v", "type", "event"}, "role event")
        if request["v"] != _PROTOCOL_VERSION or not isinstance(request["event"], dict):
            raise RoleProcessError("invalid role event")
        from gan.framework import paths
        from utils import trajectory_log
        event = request["event"]
        trajectory_log.append(paths.events_path(self.output_dir), event)
        # The seat child's settled CM summary arrives on the EVENT channel (a
        # return value would have to change three role result contracts and
        # ``_validated_result`` checks those by exact field set). Stash it so
        # the caller can record it in the cost ledger without touching the
        # result payload; a mismatched attribution is DROPPED and reported.
        if isinstance(event, dict) and event.get("type") == "cm_session_summary":
            summary = event.get("summary")
            seat = event.get("seat")
            if (isinstance(summary, dict)
                    and event.get("role") in (None, self.role)
                    and seat in (None, self._seat)):
                self.last_cm_summary = dict(summary)
            else:
                trajectory_log.append(paths.events_path(self.output_dir), {
                    "type": "cm_session_summary_mismatch", "role": self.role,
                    "seat": self._seat,
                    "got": {"role": event.get("role"), "seat": seat},
                })

    def _handle_broker_call(
        self, request: Dict[str, Any], call_id: int, role_method: str, broker: Any
    ) -> None:
        _exact_keys(
            request, {"v", "type", "id", "request_id", "method", "args", "kwargs"},
            "broker call",
        )
        if (request["v"] != _PROTOCOL_VERSION or request["id"] != call_id
                or type(request["request_id"]) is not int):
            raise RoleProcessError("invalid broker call identity")
        response = {
            "v": _PROTOCOL_VERSION,
            "type": "broker_result",
            "id": call_id,
            "request_id": request["request_id"],
        }
        try:
            response["result"] = _dispatch_broker(
                broker, request["method"], request["args"], request["kwargs"],
                expected_role=self.role,
                expected_node=self.instance,
                expected_seat=_METHOD_SEAT[role_method],
            )
            response["error"] = None
        except Exception as exc:  # sent back to the synchronous child caller
            response["result"] = None
            response["error"] = {
                "module": type(exc).__module__,
                "name": type(exc).__name__,
                "message": str(exc)[:4000],
            }
        if self._writer is None:
            raise RoleProcessError("role worker channel is not running")
        _write_message(self._writer, response)

    def close(self) -> None:
        if getattr(self, "_closed", True):
            return
        self._closed = True
        self._stop_worker()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def _dispatch_broker(
    broker: Any,
    method: Any,
    args: Any,
    kwargs: Any,
    *,
    expected_role: str,
    expected_node: Optional[str],
    expected_seat: str,
) -> Any:
    if broker is None:
        raise PermissionError("this role call has no access broker")
    if not isinstance(method, str) or not isinstance(args, list) or not isinstance(kwargs, dict):
        raise ValueError("invalid broker RPC request")
    allowed = {
        "grant", "src_dir", "granted_paths", "covers", "grant_records",
        "log_event", "check_patch", "read_trajectory",
        "read_session_trajectory", "session_trajectory_index", "build_patch",
        "editable_paths", "repo_dir",
    }
    if method not in allowed:
        raise PermissionError(f"broker method is not exposed: {method}")
    # These carry no role/node identity in args[0]/args[1] -- they are checked
    # by their own branch below instead of the generic identity test.
    if method not in {"log_event", "check_patch", "repo_dir"}:
        role_arg = args[0] if args else kwargs.get("role")
        node_arg = args[1] if len(args) > 1 else kwargs.get("node_id")
        if role_arg != expected_role:
            raise PermissionError("broker RPC role does not match the role process")
        if expected_node is not None and str(node_arg) != str(expected_node):
            raise PermissionError("broker RPC node does not match the role process instance")
    if "seat" in kwargs and kwargs.get("seat") != expected_seat:
        raise PermissionError("broker RPC seat does not match the active role method")
    if method == "check_patch":
        if len(args) != 1 or set(kwargs) != {"role", "seat"}:
            raise TypeError("check_patch expects patch, role, and seat")
        if kwargs["role"] != expected_role or kwargs["seat"] != expected_seat:
            raise PermissionError("check_patch identity does not match the active role seat")
        from gan.framework import code_repo
        return list(code_repo.check_patch(
            broker.repo_root, str(args[0]), role=expected_role, seat=expected_seat))
    if method == "build_patch":
        if len(args) != 2 or set(kwargs) != {"seat"}:
            raise TypeError("build_patch expects role and node_id")
        if args[0] != expected_role:
            raise PermissionError("build_patch role does not match the role process")
        node = (f"{args[1]}__{expected_seat}" if expected_node is not None
                else args[1])
        # The build REPORT rides the result, not a new RPC method: a caller dict
        # cannot be mutated across the process boundary, and the child needs the
        # conflict facts to explain a refused patch to the agent.
        patch = broker.build_patch(str(args[0]), node, seat=expected_seat)
        return {"patch": patch, "report": dict(broker.last_patch_report)}
    if method == "repo_dir":
        # Which repo root owns this relative path: the child already knows
        # repo_root; this only answers "which of the split roots".
        # Information guard: answer only for paths the seat already holds a
        # modify grant over -- the same truth source build_patch_from_workspace
        # reads, so "patch-visible" implies "repo_dir-answerable". Without this
        # the RPC would leak repo layout for arbitrary paths.
        if len(args) != 1 or kwargs:
            raise TypeError("repo_dir expects a single rel path")
        seat_node = (f"{expected_node}__{expected_seat}"
                     if expected_node is not None else expected_node)
        granted = set(broker.granted_paths(expected_role, seat_node,
                                           intent="modify"))
        rel = str(args[0])
        if rel not in granted and not any(
                g and rel.startswith(g.rstrip("/") + "/") for g in granted):
            raise PermissionError("repo_dir is only exposed for granted paths")
        return str(broker.repo_dir(rel))
    seat_node = (f"{expected_node}__{expected_seat}"
                 if expected_node is not None else None)
    if method not in {"log_event", "check_patch"} and seat_node is not None:
        args = list(args)
        if len(args) > 1:
            args[1] = seat_node
        else:
            kwargs = dict(kwargs)
            kwargs["node_id"] = seat_node
    if method == "grant_records":
        if len(args) != 2 or kwargs:
            raise TypeError("grant_records expects role and node_id")
        return list(broker.grants.get((str(args[0]), str(args[1])), []))
    target = getattr(broker, method)
    result = target(*args, **kwargs)
    if method == "grant":
        return {"granted": result, "last_result": broker.last_result}
    return result


class _RemoteGrants:
    def __init__(self, broker: "_RemoteBroker"):
        self._broker = broker

    def get(self, key: Any, default: Any = None) -> Any:
        if not isinstance(key, (list, tuple)) or len(key) != 2:
            return default
        records = self._broker._rpc("grant_records", [key[0], key[1]], {})
        return records if records else default


class _RemoteBroker:
    def __init__(self, reader: TextIO, writer: TextIO, call_id: int,
                 repo_root: str, output_dir: str,
                 deny_deep: bool = False, deep_view_only: bool = False,
                 shallow_prompt_only: bool = False, disable_shallow: bool = False,
                 prompt_rewrite_min_similarity: float = 0.0,
                 prompt_rewrite_min_survival: float = 0.0,
                 prompt_rewrite_max_growth: float = 0.0,
                 challenge: Optional[Dict[str, Any]] = None):
        self._reader = reader
        self._writer = writer
        self._call_id = call_id
        self._request_id = 0
        self.repo_root = repo_root
        self.output_dir = output_dir
        self.deny_deep = deny_deep
        self.deep_view_only = deep_view_only
        self.shallow_prompt_only = shallow_prompt_only
        self.disable_shallow = disable_shallow
        # R2: mirrors AccessBroker so the child's design tools see the run's
        # prompt-rewrite limit instead of a local default (a flag that is not
        # mirrored silently reads as 0.0 = gate off in the child).
        self.prompt_rewrite_min_similarity = float(prompt_rewrite_min_similarity or 0.0)
        # R2 survival + growth-cap mirrors (see AccessBroker; not mirrored =>
        # silently 0.0 in the child = gate off, the B1 lesson).
        self.prompt_rewrite_min_survival = float(prompt_rewrite_min_survival or 0.0)
        self.prompt_rewrite_max_growth = float(prompt_rewrite_max_growth or 0.0)
        # Challenge-authoring config (docs/21): read by `challenge_config()` in
        # the child. `None` == authoring unavailable (the safe default).
        self.challenge: Optional[Dict[str, Any]] = (
            dict(challenge) if isinstance(challenge, dict) else None)
        self.last_result: Dict[str, Any] = {}
        # Last patch build's three-way-merge / conflict facts (mirrored).
        self.last_patch_report: Dict[str, Any] = {}
        self.grants = _RemoteGrants(self)

    def _rpc(self, method: str, args: list[Any], kwargs: Dict[str, Any]) -> Any:
        self._request_id += 1
        request_id = self._request_id
        _write_message(self._writer, {
            "v": _PROTOCOL_VERSION,
            "type": "broker_call",
            "id": self._call_id,
            "request_id": request_id,
            "method": method,
            "args": args,
            "kwargs": kwargs,
        })
        reply = _read_message(self._reader)
        _exact_keys(
            reply, {"v", "type", "id", "request_id", "result", "error"},
            "broker result",
        )
        if (reply["v"] != _PROTOCOL_VERSION or reply["type"] != "broker_result"
                or reply["id"] != self._call_id or reply["request_id"] != request_id):
            raise RoleProcessError("broker RPC identity mismatch")
        if reply["error"] is not None:
            error = reply["error"]
            name = error.get("name") if isinstance(error, dict) else None
            message = error.get("message") if isinstance(error, dict) else "broker RPC failed"
            exc_type = {
                "PermissionError": PermissionError,
                "ValueError": ValueError,
                "TypeError": TypeError,
                "SourceAccessDisabled": SourceAccessDisabled,
            }.get(name, RuntimeError)
            raise exc_type(message)
        return reply["result"]

    def read_trajectory(self, role: str, node_id: Any, genid: Any,
                        max_chars: int, *, seat: str,
                        query: Optional[Dict[str, Any]] = None) -> Any:
        # §12.24 (CM-08): ``query`` rides as a KWARG (the protocol already
        # carries kwargs — "seat" crosses the same way), so the positional
        # list and broker_info stay untouched. The kwarg is OMITTED when no
        # query is requested, so a pre-§12.24 root-side broker keeps serving
        # plain calls; with a query, an old broker refuses it with TypeError
        # -> the tool's fail-open fallback.
        call_kwargs: Dict[str, Any] = {"seat": seat}
        if query is not None:
            call_kwargs["query"] = query
        result = self._rpc("read_trajectory",
                           [role, node_id, genid, int(max_chars)], call_kwargs)
        return result if isinstance(result, dict) else str(result)

    def read_session_trajectory(self, role: str, node_id: Any, outer: Any,
                                genid: Any, max_chars: int, *, seat: str,
                                query: Optional[Dict[str, Any]] = None) -> Any:
        call_kwargs: Dict[str, Any] = {"seat": seat}
        if query is not None:
            call_kwargs["query"] = query
        result = self._rpc("read_session_trajectory",
                           [role, node_id, outer, genid, int(max_chars)],
                           call_kwargs)
        return result if isinstance(result, dict) else str(result)

    def session_trajectory_index(self, role: str, node_id: Any, outer: Any,
                                 *, seat: str) -> list[dict[str, Any]]:
        result = self._rpc("session_trajectory_index", [role, node_id, outer],
                           {"seat": seat})
        return list(result or [])

    def build_patch(self, role: str, node_id: Any, *, seat: str,
                    report: Optional[dict] = None) -> str:
        result = self._rpc("build_patch", [role, node_id], {"seat": seat})
        if isinstance(result, dict) and "patch" in result:
            self.last_patch_report = dict(result.get("report") or {})
            if report is not None:
                report.update(self.last_patch_report)
            return str(result.get("patch") or "")
        return str(result)

    def editable_paths(self, role: str, node_id: Any, seat: str,
                       cap: int = 300) -> dict[str, list[str]]:
        result = self._rpc("editable_paths", [role, node_id, int(cap)], {"seat": seat})
        return dict(result or {})

    def grant(self, *args: Any, **kwargs: Any) -> Any:
        result = self._rpc("grant", list(args), kwargs)
        if not isinstance(result, dict) or set(result) != {"granted", "last_result"}:
            raise RoleProcessError("invalid broker grant result")
        self.last_result = result["last_result"]
        return result["granted"]

    def src_dir(self, *args: Any, **kwargs: Any) -> str:
        return self._rpc("src_dir", list(args), kwargs)

    def base_dir(self, role: str, node_id: Any) -> str:
        """Grant-time baseline snapshots, resolved LOCALLY from ``src_dir``.

        ``build_patch_from_workspace`` runs in the child on the self-improve /
        plan seats (the patch has to reach the authoritative tree through
        ``check_patch``), so the three-way-merge baseline has to be reachable
        here. Deliberately NOT a new RPC method: ``src_dir`` is already
        mirrored and ``.gan_base`` is a sibling of ``src`` inside the seat's own
        workspace. A path the seat cannot read just makes the snapshot probe
        fail-safe (``os.path.isfile`` -> False), i.e. the old 2-way behaviour.
        """
        return os.path.join(os.path.dirname(str(self.src_dir(role, node_id))),
                            ".gan_base")

    def repo_dir(self, rel: str) -> str:
        """Split-repo owner of ``rel`` (patch building needs it)."""
        return str(self._rpc("repo_dir", [str(rel)], {}))

    def granted_paths(self, *args: Any, **kwargs: Any) -> list[str]:
        return self._rpc("granted_paths", list(args), kwargs)

    def covers(self, *args: Any, **kwargs: Any) -> bool:
        return self._rpc("covers", list(args), kwargs)

    def repo_dir(self, rel: str) -> str:
        # Owning repo root for a granted rel path (P4a/P4b multi-repo
        # routing); the outer-worker side answers only for granted paths.
        return str(self._rpc("repo_dir", [rel], {}))

    def check_patch(self, patch: str, *, role: str, seat: str) -> Any:
        return tuple(self._rpc("check_patch", [patch], {"role": role, "seat": seat}))

    def log_event(self, *args: Any, **kwargs: Any) -> None:
        self._rpc("log_event", list(args), kwargs)


def _error_payload(exc: BaseException) -> Dict[str, str]:
    return {
        "module": type(exc).__module__,
        "name": type(exc).__name__,
        "message": str(exc)[:4000],
    }


def _runtime_report() -> Dict[str, Any]:
    status = {}
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as handle:
            for line in handle:
                if ":" in line:
                    key, value = line.split(":", 1)
                    status[key] = value.strip()
    except OSError:
        pass
    return {
        "pid": os.getpid(),
        "euid": os.geteuid() if hasattr(os, "geteuid") else None,
        "egid": os.getegid() if hasattr(os, "getegid") else None,
        "role": os.environ.get("GAN_ROLE_NAME"),
        "seat": os.environ.get("GAN_ROLE_SEAT"),
        "instance": os.environ.get("GAN_ROLE_INSTANCE") or None,
        "no_new_privs": status.get("NoNewPrivs"),
        "cap_eff": status.get("CapEff"),
    }


def _worker_main() -> None:
    reader = sys.stdin
    protocol_writer = sys.stdout
    relay = None
    try:
        init = _read_message(reader)
        _exact_keys(
            init,
            {"v", "type", "role", "model", "output_dir", "instance", "code_root",
             "attempt_id", "reasoning_effort"},
            "init request",
        )
        if init["v"] != _PROTOCOL_VERSION or init["type"] != "init":
            raise RoleProcessError("unsupported role IPC version")
        role_name = init["role"]
        if role_name not in _ROLE_METHODS:
            raise ValueError(f"unsupported role process: {role_name}")
        expected_role = os.environ.get("GAN_ROLE_NAME", "")
        expected_seat = os.environ.get("GAN_ROLE_SEAT", "")
        expected_instance = os.environ.get("GAN_ROLE_INSTANCE", "")
        if (expected_role != role_name
                or expected_seat not in {_METHOD_SEAT[m] for m in _ROLE_METHODS[role_name]}
                or expected_instance != str(init["instance"] or "")):
            raise PermissionError("role worker capability descriptor does not match init")
        if os.environ.get("GAN_ROLE_BOUNDARY") == "1":
            token_path = os.environ.get("GAN_ROLE_PROXY_TOKEN_FILE", "")
            if not token_path:
                raise PermissionError("role worker proxy capability is missing")
            with open(token_path, "rb") as handle:
                proxy_token_raw = handle.read(4097)
            if (not proxy_token_raw or len(proxy_token_raw) > 4096
                    or b"\x00" in proxy_token_raw):
                raise PermissionError("role worker proxy capability is invalid")
            try:
                proxy_token = proxy_token_raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PermissionError("role worker proxy capability is invalid") from exc
            if not proxy_token.startswith("sk-gan-"):
                raise PermissionError("role worker proxy capability is invalid")
            os.environ[f"GAN_PROXY_{role_name.upper()}_TOKEN"] = proxy_token
            proxy_socket = os.environ.get("GAN_LLM_PROXY_UNIX", "")
            if not proxy_socket:
                raise PermissionError("role worker proxy socket is missing")
            from gan.framework.llm_relay import LocalLLMRelay
            relay = LocalLLMRelay(proxy_socket, proxy_token)
            relay_port = relay.start()
            os.environ["OPENAI_API_BASE"] = f"http://127.0.0.1:{relay_port}/v1"
            os.environ.pop("OPENAI_API_KEY", None)
        from gan.framework import paths as role_paths
        from utils import trajectory_log as role_trajectory_log
        original_append = role_trajectory_log.append
        original_reset = role_trajectory_log.reset
        event_path = os.path.realpath(role_paths.events_path(init["output_dir"]))
        # F5 P1 (docs/19 §12.28): the trajectory write authority moves to the
        # parent — EVERY append under the output trajectory tree (main
        # stream + llm_calls sidecar) and every reset is FORWARDED; the
        # child keeps local write only for paths outside both sinks (there
        # are none under the granted roots once role_broker drops the
        # trajectory grant).
        traj_root = os.path.realpath(os.path.join(init["output_dir"], "trajectory"))
        output_root = os.path.realpath(init["output_dir"])

        def _traj_rel(path: str) -> Optional[str]:
            rp = os.path.realpath(path)
            if not rp.startswith(traj_root + os.sep):
                return None
            return os.path.relpath(rp, output_root)

        def append_with_parent_event(path: str, record: Dict[str, Any],
                                     max_bytes: Optional[int] =
                                     role_trajectory_log.DEFAULT_MAX_BYTES) -> None:
            if os.path.realpath(path) == event_path:
                _write_message(protocol_writer, {
                    "v": _PROTOCOL_VERSION, "type": "event", "event": record,
                })
                return
            rel = _traj_rel(path)
            if rel is not None:
                _write_message(protocol_writer, {
                    "v": _PROTOCOL_VERSION, "type": "traj_row",
                    "rel": rel, "traj_record": record,
                })
                return
            original_append(path, record, max_bytes=max_bytes)

        def reset_with_parent_event(path: str) -> None:
            rel = _traj_rel(path)
            if rel is not None:
                _write_message(protocol_writer, {
                    "v": _PROTOCOL_VERSION, "type": "traj_reset", "rel": rel,
                })
                return
            original_reset(path)

        role_trajectory_log.append = append_with_parent_event
        role_trajectory_log.reset = reset_with_parent_event
        with contextlib.redirect_stdout(sys.stderr):
            if role_name == "planner":
                from gan.roles.planner import Planner as RoleClass
            else:
                from gan.roles.evaluator import Evaluator as RoleClass
            # B46 ledger gate across the process boundary: WriterToken is an
            # identity (run_dir), not a secret, and cannot be pickled through
            # the IPC channel; the child mints ITS process-local token via the
            # single sanctioned entry from the parent-supplied run identity.
            # The agent-facing forgery face stays closed (the AST gate refuses
            # agent-owned modules importing the guarded writer modules); the
            # "minted once per run" invariant becomes "minted once per
            # process", which is the price of seat-process isolation.
            from gan.framework.ledger import open_run as _ledger_open_run
            role = RoleClass(
                init["model"], init["output_dir"], instance=init["instance"],
                code_root=init["code_root"], attempt_id=init["attempt_id"],
                reasoning_effort=init.get("reasoning_effort"),
                ledger_writer=_ledger_open_run(init["output_dir"]),
            )
        _write_message(protocol_writer, {
            "v": _PROTOCOL_VERSION,
            "type": "ready",
            "assembly_report": role.assembly_report,
            "runtime": _runtime_report(),
        })
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        _write_message(protocol_writer, {
            "v": _PROTOCOL_VERSION, "type": "error", "error": _error_payload(exc)
        })
        if relay is not None:
            relay.close()
        return

    while True:
        request: Dict[str, Any] = {}
        try:
            request = _read_message(reader)
            if request.get("type") == "shutdown":
                _exact_keys(request, {"v", "type"}, "shutdown request")
                if relay is not None:
                    relay.close()
                return
            _exact_keys(
                request,
                {"v", "type", "id", "method", "args", "kwargs", "has_broker",
                 "broker_info", "role_state"},
                "call request",
            )
            call_id = request["id"]
            method = request["method"]
            if (request["v"] != _PROTOCOL_VERSION or request["type"] != "call"
                    or type(call_id) is not int or method not in _ROLE_METHODS[role_name]
                    or _METHOD_SEAT.get(method) != expected_seat
                    or not isinstance(request["args"], list)
                    or not isinstance(request["kwargs"], dict)):
                raise RoleProcessError("invalid role call request")
            state = _validated_role_state(request["role_state"])
            role.session_token_budget = state["token_budget"]
            role.attempt_id = state["attempt_id"]
            role.tool_timeout_s = state["tool_timeout_s"]
            # Reserved cost keys / CM seam (docs/10 §11 D10-D11) ACROSS the
            # process boundary: the parent sent the already-clamped keys and
            # the named module STEMS; this child resolves them in ITS OWN
            # namespace and builds the session HERE (the seam is consumed
            # mid-conversation in this process, so nothing about it can live
            # in the parent). Every resolution gap / build failure SPEAKS on
            # the event channel -- a session that silently did not exist is
            # exactly the failure this transport closes.
            from gan.framework import cm_wiring
            cm_value = state["cm"]
            cm_genid = None
            cm_problems = cm_wiring.check_descriptor(cm_value)
            if cm_problems:
                raise RoleProcessError(
                    "invalid cm descriptor: " + "; ".join(cm_problems))
            role.session_cm_mode = ((cm_value or {}).get("session_cm_mode"))
            role.cm_session = None
            if cm_value is not None:
                cm_genid = cm_value.get("genid")

                # Attribution (docs/19 §12.68): role+seat alone cannot tell the
                # MAIN plan seat from the fixed-root evaluation's plan seat --
                # both are ``planner/plan`` and both live in one events.jsonl,
                # while their trajectories sit in different outer trees. The
                # instance label (``outer_<N>`` / ``outer_<N>_eval``) and the
                # generation are stamped onto EVERY CM event here, which is the
                # only place the child knows both.
                _cm_instance = os.environ.get("GAN_ROLE_INSTANCE") or None
                _cm_genid = (None if cm_genid is None else str(cm_genid))

                def _cm_sink(event: Dict[str, Any]) -> None:
                    # Ride the framework event stream: an append onto the
                    # events path is forwarded to the parent (see the patched
                    # ``trajectory_log.append`` above) and lands in ITS
                    # events.jsonl -- the same sink the in-process loop uses
                    # (``log_event``), so a driver-mode session is audited
                    # identically. Attribution is added here because no
                    # ``loop.log_event`` wrapper exists in this process.
                    role_trajectory_log.append(
                        role_paths.events_path(init["output_dir"]),
                        {**event, "role": role_name, "seat": expected_seat,
                         "genid": _cm_genid, "instance": _cm_instance})

                try:
                    cm_session, cm_report = cm_wiring.build_from_descriptor(
                        cm_value, role=role_name,
                        output_dir=init["output_dir"],
                        code_root=init["code_root"], emit=_cm_sink)
                    role.cm_session = cm_session
                except Exception as exc:  # noqa: BLE001 -- fail-open, must SPEAK
                    cm_report = {"problems": [{"kind": "build", "stem": None,
                                               "reason": f"{type(exc).__name__}: {exc}",
                                               "tried": []}]}
                for prob in (cm_report.get("problems") or []):
                    _cm_sink({"type": "cm_module_unresolved",
                              "kind": prob.get("kind"),
                              "stem": prob.get("stem"),
                              "reason": prob.get("reason"),
                              "tried": list(prob.get("tried") or [])})
                _cm_sink({"type": "cm_session_built",
                          "mode": cm_report.get("mode"),
                          "assembly": bool(cm_report.get("assembly_path")),
                          "policy": bool(cm_report.get("policy_path")),
                          "traj_kept": int(cm_report.get("traj_kept") or 0),
                          "traj_skipped": list(cm_report.get("traj_skipped") or [])})
                if cm_report.get("traj_skipped"):
                    # R6 (docs/19 §12.37): the child-side demotion rides its
                    # OWN event, symmetric with the parent-side
                    # cm_traj_skipped — a fields-only signal is invisible to
                    # event scans, and "parent says kept, child says
                    # skipped" must be loud from BOTH sides.
                    _cm_sink({"type": "cm_traj_skipped", "side": "child",
                              "count": len(cm_report["traj_skipped"]),
                              "labels": list(cm_report["traj_skipped"])[:20]})
            args = list(request["args"])
            kwargs = dict(request["kwargs"])
            if request["has_broker"]:
                info = request["broker_info"]
                if not isinstance(info, dict) or set(info) != {
                        "repo_root", "output_dir", "deny_deep", "deep_view_only",
                        "shallow_prompt_only", "disable_shallow",
                        "prompt_rewrite_min_similarity",
                        "prompt_rewrite_min_survival",
                        "prompt_rewrite_max_growth", "challenge"}:
                    raise RoleProcessError("invalid broker info")
                remote = _RemoteBroker(
                    reader, protocol_writer, call_id,
                    info["repo_root"], info["output_dir"],
                    deny_deep=bool(info.get("deny_deep", False)),
                    deep_view_only=bool(info.get("deep_view_only", False)),
                    shallow_prompt_only=bool(info.get("shallow_prompt_only", False)),
                    disable_shallow=bool(info.get("disable_shallow", False)),
                    prompt_rewrite_min_similarity=float(
                        info.get("prompt_rewrite_min_similarity", 0.0) or 0.0),
                    prompt_rewrite_min_survival=float(
                        info.get("prompt_rewrite_min_survival", 0.0) or 0.0),
                    prompt_rewrite_max_growth=float(
                        info.get("prompt_rewrite_max_growth", 0.0) or 0.0),
                    challenge=(dict(info["challenge"])
                               if isinstance(info.get("challenge"), dict) else None))
                index = _BROKER_POSITION[method]
                if len(args) > index:
                    args[index] = remote
                else:
                    kwargs["broker"] = remote
            try:
                with contextlib.redirect_stdout(sys.stderr):
                    sink = getattr(role, method)
                    # Filter kwargs against the REAL method signature. The IPC
                    # proxy forwards ``**kwargs`` verbatim, so a kwarg the
                    # child's (possibly older, resumed) code does not declare
                    # must be dropped here — the exact TypeError the caller's
                    # ``_cost_statement_accepted`` probe exists to avoid.
                    try:
                        sig = inspect.signature(sink)
                    except (TypeError, ValueError):
                        sig = None
                    if sig is not None and not any(
                            p.kind is inspect.Parameter.VAR_KEYWORD
                            for p in sig.parameters.values()):
                        kwargs = {k: v for k, v in kwargs.items()
                                  if k in sig.parameters}
                    result = sink(*args, **kwargs)
            finally:
                purge_skipped: List[str] = []
                try:
                    purge_skipped = _purge_role_workspace(
                        init["output_dir"], role_name,
                        f"{init['instance']}__{expected_seat}")
                finally:
                    # Settled CM session -> ONE summary record on the event
                    # channel (docs/10 §11 D11). Emitted on the failure path
                    # too: the turns that DID run are a fact worth recording,
                    # and the parent's cost ledger must not read "no session"
                    # for a session that existed and then failed.
                    try:
                        if role.cm_session is not None:
                            cm_wiring.emit_summary(
                                role.cm_session, role=role_name,
                                seat=expected_seat, genid=cm_genid,
                                event_path=role_paths.events_path(
                                    init["output_dir"]))
                    except Exception as exc:  # noqa: BLE001 -- audit-only
                        try:
                            role_trajectory_log.append(
                                role_paths.events_path(init["output_dir"]),
                                {"type": "cm_session_summary_failed",
                                 "role": role_name, "seat": expected_seat,
                                 "reason": f"{type(exc).__name__}: {exc}"[:200]})
                        except Exception:  # noqa: BLE001 -- sink is down
                            pass
                    finally:
                        role.cm_session = None
                # PURGE REPORT (P2-3): a partial clean-up must be VISIBLE, not
                # only audible. stderr carries it into the arm log, but a log is
                # not an audit stream -- the same `events_path` append is
                # forwarded to the parent (patched trajectory append) and lands
                # in events.jsonl, so a scanner can count how often the seat
                # tree survives. Emitted on the success path too: the leftover
                # entries are the fact, and "it exited 0" must not hide them.
                if purge_skipped:
                    try:
                        role_trajectory_log.append(
                            role_paths.events_path(init["output_dir"]),
                            {"type": "workspace_purge_skipped",
                             "role": role_name, "seat": expected_seat,
                             "instance": init["instance"],
                             "count": len(purge_skipped),
                             "entries": purge_skipped[:20]})
                    except Exception:  # noqa: BLE001 -- sink is down
                        pass
            if dataclasses.is_dataclass(result):
                result = dataclasses.asdict(result)
            _json_bytes(result)
            _write_message(protocol_writer, {
                "v": _PROTOCOL_VERSION,
                "type": "result",
                "id": call_id,
                "result": result,
                "assembly_report": role.assembly_report,
            })
        except EOFError:
            if relay is not None:
                relay.close()
            return
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            _write_message(protocol_writer, {
                "v": _PROTOCOL_VERSION,
                "type": "error",
                "id": request.get("id") if isinstance(request, dict) else None,
                "error": _error_payload(exc),
            })


def main() -> None:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--worker", action="store_true")
    args = parser.parse_args()
    if not args.worker:
        parser.error("this module is an internal role worker")
    _worker_main()


if __name__ == "__main__":
    main()
