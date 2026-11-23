"""On-demand source-code access gating.

Default surface for planner/evaluator is **config + operators**. Source code is
only *transferred* into a role workspace after the agent explicitly calls the
``request_source_access`` tool. Because the files are physically absent from any
role workspace until granted, isolation is real (path absence + workspace
confinement), not a prompt convention.

Current rules:
- **Allowlist by role** (``gan/framework/frozen.py``): only paths inside the
  role's read/write roots may be granted; everything else is denied by default.
- **Anti-recursion / anti-blowup guard**: refuse the repo root, refuse any source
  that contains its own destination, ignore the output tree, and cap file count
  and total bytes per grant.
- Grants are audited to ``logs/events.jsonl`` and to the node metadata.
"""
from __future__ import annotations

import fnmatch
import glob
import json
import os
import shutil
import stat
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from gan.framework import frozen, paths
from gan.framework.repo_roots import RepoRoots
from gan.framework.context import (  # noqa: F401
    AccessContext,
    get_access_context,
    reset_access_context,
    set_access_context,
)


class SourceAccessDisabled(RuntimeError):
    """Raised by ``AccessBroker.grant`` when ``source_access.deny_deep`` is on.

    The deep surface is frozen for the whole run (ablation arm): every deep
    source-access request is refused up front. Deep tools catch this and return
    a TERMINAL do-not-retry message instead of letting the agent burn turns.
    """


class AccessBroker:
    def __init__(
        self,
        repo_root: str | os.PathLike,
        output_dir: str | os.PathLike,
        workspaces_dir: Optional[str | os.PathLike] = None,
        deny_paths: Optional[List[str]] = None,
        deny_deep: bool = False,
        deep_view_only: bool = False,
        shallow_prompt_only: bool = False,
        disable_shallow: bool = False,
        prompt_rewrite_min_similarity: float = 0.0,
        prompt_rewrite_min_survival: float = 0.0,
        prompt_rewrite_max_growth: float = 0.0,
        max_files: int = 500,
        max_bytes: int = 50 * 1024 * 1024,
        roots: Optional[Any] = None,
    ):
        self.repo_root = os.path.abspath(str(repo_root))
        self._repo_real = os.path.realpath(self.repo_root)
        self.roots = roots if roots is not None else RepoRoots.single(self.repo_root)
        self.output_dir = os.path.abspath(str(output_dir))
        self.workspaces_dir = os.path.abspath(
            str(workspaces_dir) if workspaces_dir is not None
            else paths.workspaces_dir(self.output_dir)
        )
        # explicit extra denies (back-compat / tests); allowlist is authoritative
        self.deny_paths = list(deny_paths or [])
        self.deny_deep = deny_deep
        # B-group ablation switches (docs/11):
        #   deep_view_only     (B2) -- view grants ok, modify grants refused
        #   shallow_prompt_only(B3) -- deep surface frozen entirely (like
        #                             deny_deep) + shallow limited to prompt
        #   disable_shallow    (B4) -- shallow design operators frozen (deep ok)
        # B4 (disable_shallow) is enforced at the DESIGN tool layer, not here;
        # the broker only gates the deep (source-access) surface.
        self.deep_view_only = bool(deep_view_only)
        self.shallow_prompt_only = bool(shallow_prompt_only)
        self.disable_shallow = bool(disable_shallow)
        # CHALLENGE authoring config (docs/21). Not an ablation and not a
        # permission: it is the run's feature switch, read by the evaluator /
        # planner tools through `context.challenge_config()`. Set by whoever
        # builds the loop (None == authoring unavailable, the safe default), and
        # mirrored onto the child's `_RemoteBroker` like every other config value
        # that a tool reads -- an unmirrored key would read as "disabled" there
        # and turn the mechanism off silently.
        self.challenge: Optional[Dict[str, Any]] = None
        # R2 design-write limit (NOT an ablation switch): a prompt write below
        # this CHARACTER-level similarity to the text it replaces is a wholesale
        # rewrite and is refused by set_prompt.prompt_rewrite_error. Enforced at
        # the DESIGN tool layer (like B4), carried here so the role CHILD can
        # read it through broker_info; 0.0 = gate off.
        self.prompt_rewrite_min_similarity = float(prompt_rewrite_min_similarity or 0.0)
        # R2 survival semantics (survival = matched chars / previous length) +
        # the explicit per-write growth cap (0 = off). Mirrored to the child
        # through broker_info exactly like the legacy similarity key.
        self.prompt_rewrite_min_survival = float(prompt_rewrite_min_survival or 0.0)
        self.prompt_rewrite_max_growth = float(prompt_rewrite_max_growth or 0.0)
        self.max_files = int(max_files)
        self.max_bytes = int(max_bytes)
        self.grants: Dict[tuple, List[Dict[str, Any]]] = {}
        self._trajectory_scopes: Dict[tuple, List[Any]] = {}
        # The result of the LAST grant call, empty before any grant. Readers
        # must not depend on grant() having run first: the attribute is part of
        # the documented audit surface (see the ``grant`` docstring).
        # THREAD-LOCAL on purpose: parallel role self-improvement sessions grant
        # through the SAME broker object, and a shared slot would let one
        # session read the other's skipped/denied audit (observed failure class).
        self._last_result_tls = threading.local()
        # Last patch build's three-way-merge audit (``merged`` / ``conflicts``).
        # Thread-local for the same reason as ``last_result``: the parallel
        # self-improve sessions build patches through one broker object.
        self._last_patch_tls = threading.local()

    @property
    def last_result(self) -> Dict[str, Any]:
        return getattr(self._last_result_tls, "value", None) or {}

    @last_result.setter
    def last_result(self, value: Dict[str, Any]) -> None:
        self._last_result_tls.value = value

    @property
    def last_patch_report(self) -> Dict[str, Any]:
        return getattr(self._last_patch_tls, "value", None) or {}

    @last_patch_report.setter
    def last_patch_report(self, value: Dict[str, Any]) -> None:
        self._last_patch_tls.value = value

    # -- workspace ---------------------------------------------------------
    def workspace(self, role: str, node_id: Any) -> str:
        p = os.path.join(self.workspaces_dir, role, str(node_id))
        os.makedirs(p, exist_ok=True)
        return p

    def src_dir(self, role: str, node_id: Any) -> str:
        p = os.path.join(self.workspace(role, node_id), "src")
        os.makedirs(p, exist_ok=True)
        return p

    def repo_dir(self, rel: str) -> str:
        """Repo dir owning ``rel`` (== repo_root in single layout)."""
        return self.roots.repo_dir(rel) or self.repo_root

    # -- grant-time baseline + backups (deep-write recovery) -----------------
    # ``.gan_base`` holds the bytes a workspace copy was made FROM. The patch
    # builder uses it as the a-side of a THREE-WAY merge, so a baseline that
    # moved after the grant (another session's commit, a role's own earlier
    # patch) no longer turns the session's edit into "patch does not apply".
    _BASE_DIRNAME = ".gan_base"
    _BACKUP_DIRNAME = "_backup"

    def base_dir(self, role: str, node_id: Any) -> str:
        p = os.path.join(self.workspace(role, node_id), self._BASE_DIRNAME)
        os.makedirs(p, exist_ok=True)
        return p

    def backup_root(self, role: str, node_id: Any) -> str:
        """Backup area for one role instance.

        Deliberately OUTSIDE ``workspaces/<role>/<node_id>`` -- that directory is
        purged on every session boundary, so a backup stored inside it would be
        deleted together with the thing it is meant to preserve.
        """
        p = os.path.join(self.workspaces_dir, self._BACKUP_DIRNAME,
                         str(role), str(node_id))
        os.makedirs(p, exist_ok=True)
        return p

    def _next_backup_seq(self, role: str, node_id: Any) -> str:
        root = self.backup_root(role, node_id)
        try:
            used = [int(n) for n in os.listdir(root) if n.isdigit()]
        except OSError:
            used = []
        return f"{max(used, default=0) + 1:03d}"

    @staticmethod
    def _safe_copy(src: str, dst: str) -> None:
        """Copy file CONTENT into ``dst`` without needing ownership of it.

        ``shutil.copy2`` = copyfile + copystat, and copystat's chmod/utime raise
        ``PermissionError: [Errno 1] Operation not permitted`` when ``dst`` already
        exists and belongs to another uid -- which is exactly the state of a
        workspace copy being refreshed (the file was created by the broker, the
        refresh may run as the role's own uid). Writing a temp sibling and
        RENAMING it over the target needs only directory write access, and is
        atomic besides.
        """
        parent = os.path.dirname(dst) or "."
        os.makedirs(parent, exist_ok=True)
        tmp = os.path.join(parent, f".gan-tmp-{os.getpid()}-{os.urandom(4).hex()}")
        try:
            shutil.copyfile(src, tmp)
            try:
                shutil.copystat(src, tmp)
            except OSError:
                # metadata is cosmetic here; never fail a grant over it
                pass
            # The workspace root carries a DEFAULT ACL for the role, but a
            # default ACL is masked by the creating process's umask: the loop
            # runs at 0o077, so copyfile's 0666 lands as 0600 and the inherited
            # ``u:<role>:rwx`` entry becomes ``#effective:---``. The role then
            # cannot even READ its own granted copy -- measured 2026-11-02
            # (verify_deep_v3: `_read_lines(b_file)` PermissionError killed the
            # planner self-improve seat; `sudo -u rsi_gan_planner head` on the
            # workspace copy = Permission denied). Set the group bits
            # EXPLICITLY (which rewrites the ACL mask) so the inherited role
            # entry stays effective, without touching ownership.
            try:
                os.chmod(tmp, 0o660)
            except OSError:
                pass
            os.replace(tmp, dst)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _snapshot_base(self, source: str, base_root: str, rel: str) -> None:
        """Record the grant-time baseline bytes (idempotent, best effort)."""
        try:
            if os.path.isdir(source):
                dest = os.path.join(base_root, rel)
                for dirpath, _dirs, files in os.walk(source):
                    for name in files:
                        full = os.path.join(dirpath, name)
                        sub = os.path.relpath(full, source).replace(os.sep, "/")
                        target = os.path.join(dest, *sub.split("/"))
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        self._safe_copy(full, target)
            else:
                dest = os.path.join(base_root, *rel.split("/"))
                self._safe_copy(source, dest)
        except OSError as exc:
            self.log_event({"type": "grant_base_snapshot_failed", "path": rel,
                            "error": f"{type(exc).__name__}: {exc}"[:160],
                            "ts": time.time()})

    def _backup_file(self, source: str, backup_dir: str, rel: str) -> None:
        """Keep the current workspace bytes before they are overwritten."""
        try:
            target = os.path.join(backup_dir, *rel.split("/"))
            self._safe_copy(source, target)
        except OSError as exc:
            self.log_event({"type": "workspace_backup_failed", "path": rel,
                            "error": f"{type(exc).__name__}: {exc}"[:160],
                            "ts": time.time()})

    def _backup_session_src(self, role: str, node_id: Any, reason: str) -> Optional[str]:
        """Preserve the files a session actually CHANGED before the workspace is
        purged. Files identical to their ``.gan_base`` snapshot are skipped, so a
        backup contains only real edits (small, and directly usable)."""
        root = os.path.join(self.workspaces_dir, str(role), str(node_id))
        src = os.path.join(root, "src")
        base = os.path.join(root, self._BASE_DIRNAME)
        if not os.path.isdir(src):
            return None
        changed: List[str] = []
        try:
            for dirpath, _dirs, files in os.walk(src):
                for name in files:
                    full = os.path.join(dirpath, name)
                    rel = os.path.relpath(full, src).replace(os.sep, "/")
                    base_file = os.path.join(base, *rel.split("/"))
                    try:
                        if os.path.isfile(base_file):
                            with open(full, "rb") as a, open(base_file, "rb") as b:
                                if a.read() == b.read():
                                    continue
                    except OSError:
                        pass
                    changed.append(rel)
        except OSError:
            return None
        if not changed:
            return None
        seq = self._next_backup_seq(role, node_id)
        dest = os.path.join(self.backup_root(role, node_id), seq)
        for rel in changed:
            self._backup_file(os.path.join(src, *rel.split("/")), dest, rel)
        self.log_event({"type": "workspace_backup", "reason": reason,
                        "role": str(role), "node_id": str(node_id),
                        "dir": dest, "files": sorted(changed)[:50],
                        "count": len(changed), "ts": time.time()})
        return dest

    def clear_workspace(self, role: str) -> None:
        """Drop a role's granted-source workspace (called on instance refresh).

        Granted source is copied into the workspace on demand, so clearing it is
        safe: it is never the only copy.

        A failed clear QUARANTINES the role workspace instead of leaving a stale
        tree behind.  Renaming the whole role directory needs write permission
        only on ``workspaces/`` (owned by the run user), never traversal of a
        role-owned ``0700`` subtree -- so a permission failure cannot keep stale
        source readable by the next session.  Grants and trajectory scopes are
        dropped in every outcome; if quarantine itself fails the error is
        re-raised (fail closed, never silently continue on a stale tree).

        Every instance that still holds EDITED files is backed up first (under
        ``workspaces/_backup/<role>/<instance>/``, outside the cleared tree) --
        the outer boundary is otherwise a silent delete of any deep edit whose
        patch did not land.
        """
        p = os.path.join(self.workspaces_dir, role)
        for node_id in sorted(os.listdir(p)) if os.path.isdir(p) else []:
            if node_id.startswith("."):
                continue
            try:
                self._backup_session_src(role, node_id, "workspace_clear")
            except OSError as exc:
                self.log_event({"type": "workspace_backup_failed",
                                "role": str(role), "node_id": str(node_id),
                                "error": f"{type(exc).__name__}: {exc}"[:160],
                                "ts": time.time()})
        if os.path.isdir(p):
            try:
                shutil.rmtree(p)
            except OSError as exc:
                quarantine = self._quarantine_role(role)
                self._drop_role_grants(role)
                self._drop_role_scopes(role)
                self.log_event({
                    "type": "workspace_cleanup_failed", "role": str(role),
                    "phase": "clear_workspace",
                    "error": f"{type(exc).__name__}: {exc}"[:160],
                    "quarantined": bool(quarantine),
                    "quarantine_path": quarantine,
                    "ts": time.time(),
                })
                if quarantine is None:
                    raise
                return
        self._drop_role_grants(role)
        self._drop_role_scopes(role)

    @staticmethod
    def _purge_dir_fd(fd: int) -> None:
        for name in os.listdir(fd):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISDIR(info.st_mode):
                child = os.open(
                    name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=fd,
                )
                try:
                    AccessBroker._purge_dir_fd(child)
                finally:
                    os.close(child)
                os.rmdir(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)

    def _reset_session(self, role: str, node_id: Any) -> None:
        key = (str(role), str(node_id))
        root = os.path.join(self.workspaces_dir, str(role), str(node_id))
        # Preserve real edits before they are purged: the reset used to be silent,
        # so a rejected patch destroyed a session's work with no trace. The
        # backup is the "undo" the deep-write flow needs.
        if node_id is not None:
            self._backup_session_src(role, node_id, "session_reset")
        try:
            if os.path.lexists(root):
                if os.name == "posix":
                    fd = os.open(
                        root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    )
                    try:
                        self._purge_dir_fd(fd)
                    finally:
                        os.close(fd)
                else:
                    for name in os.listdir(root):
                        path = os.path.join(root, name)
                        if os.path.isdir(path) and not os.path.islink(path):
                            shutil.rmtree(path)
                        else:
                            os.unlink(path)
        except OSError as exc:
            # A role-owned 0700 directory can defeat the recursive purge.  Move
            # the whole instance tree aside (rename needs only the parent's write
            # permission), so the next session starts empty and the old bytes are
            # retained as quarantine evidence rather than served again.
            quarantine = self._quarantine_instance(role, node_id)
            self.log_event({
                "type": "workspace_cleanup_failed", "role": str(role),
                "node_id": str(node_id), "phase": "session_reset",
                "error": f"{type(exc).__name__}: {exc}"[:160],
                "quarantined": bool(quarantine),
                "quarantine_path": quarantine,
                "ts": time.time(),
            })
            if quarantine is None:
                raise
        finally:
            # The capability surface is revocable even when the bytes are not:
            # never leave grants/scopes pointing at a workspace we failed to
            # purge or quarantine.
            self.grants.pop(key, None)
            self._trajectory_scopes.pop(key, None)

    def _quarantine_instance(self, role: str, node_id: Any) -> Optional[str]:
        """Rename one instance workspace into ``workspaces/_quarantine``."""
        root = os.path.join(self.workspaces_dir, str(role), str(node_id))
        if not os.path.lexists(root):
            return None
        dest = os.path.join(self.workspaces_dir, "_quarantine", str(role),
                            f"{node_id}-{time.time_ns()}")
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.replace(root, dest)
            return dest
        except OSError:
            return None

    def _quarantine_role(self, role: str) -> Optional[str]:
        """Rename one role workspace root into ``workspaces/_quarantine``."""
        root = os.path.join(self.workspaces_dir, str(role))
        if not os.path.lexists(root):
            return None
        dest = os.path.join(self.workspaces_dir, "_quarantine", str(role),
                            f"{time.time_ns()}")
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            os.replace(root, dest)
            return dest
        except OSError:
            return None

    def _drop_role_scopes(self, role: str) -> None:
        for k in [k for k in self._trajectory_scopes if k[0] == role]:
            self._trajectory_scopes.pop(k, None)

    def begin_session(self, role: str, node_id: Any) -> None:
        """Start with no grant, trajectory, or workspace state from an earlier call."""
        self._reset_session(role, node_id)

    def end_session(self, role: str, node_id: Any) -> None:
        """Revoke one exact role/seat call's filesystem and read capabilities."""
        self._reset_session(role, node_id)

    def _drop_role_grants(self, role: str) -> None:
        for k in [k for k in self.grants if k[0] == role]:
            self.grants.pop(k, None)

    # -- path safety -------------------------------------------------------
    def _safe_join(self, root: str, rel: str) -> str:
        rel = str(rel).replace("\\", "/").lstrip("/")
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise ValueError(f"unsafe path: {rel}")
        return os.path.join(root, *parts)

    def _output_ignored(self, dirpath: str, names: List[str]) -> List[str]:
        out_real = os.path.realpath(self.output_dir)
        ws_real = os.path.realpath(self.workspaces_dir)
        ign = []
        for n in names:
            full = os.path.realpath(os.path.join(dirpath, n))
            if full == out_real or full.startswith(out_real + os.sep):
                ign.append(n)
            elif full == ws_real or full.startswith(ws_real + os.sep):
                ign.append(n)
            elif n == "__pycache__":
                # Never pull compiled caches into a granted workspace copy
                # (byte-identical to the repo side, so no patch diff — pure
                # workspace noise).
                ign.append(n)
        return ign

    def _within_caps(self, source: str) -> bool:
        if os.path.isfile(source):
            try:
                return os.path.getsize(source) <= self.max_bytes
            except OSError:
                return False
        n = 0
        total = 0
        for dirpath, _dirs, files in os.walk(source):
            for name in files:
                n += 1
                if n > self.max_files:
                    return False
                try:
                    total += os.path.getsize(os.path.join(dirpath, name))
                except OSError:
                    pass
                if total > self.max_bytes:
                    return False
        return True

    def _grant_concrete(self, rel: str, src_root: str, granted: List[str],
                        denied_list: List[str], missing: List[str],
                        if_absent: bool = False,
                        skipped: Optional[List[str]] = None,
                        base_root: Optional[str] = None,
                        backup_dir: Optional[str] = None,
                        discarded: Optional[List[str]] = None) -> None:
        """Copy one concrete repo-relative path into the workspace (with guards).

        With ``if_absent``, an existing workspace copy is NEVER overwritten -- it may
        hold this session's ``edit_source`` edits or ``unregister_component``
        deletions. The path is still reported as granted (and listed in ``skipped``)
        so the patch builder keeps tracking it.

        ``base_root`` records the grant-time baseline (three-way merge input);
        ``backup_dir`` preserves the bytes about to be overwritten and the rel
        paths are appended to ``discarded``.
        """
        try:
            s = self._safe_join(self.repo_dir(rel), rel)
        except ValueError:
            denied_list.append(rel)
            return
        if not os.path.exists(s):
            missing.append(rel)
            return
        try:
            d = self._safe_join(src_root, rel)
        except ValueError:
            denied_list.append(rel)
            return
        # anti-recursion: never copy a tree into itself / the repo into a subdir
        rs, rd = os.path.realpath(s), os.path.realpath(d)
        if rs == self._repo_real or rd == rs or rd.startswith(rs + os.sep) or rs.startswith(rd + os.sep):
            denied_list.append(rel)
            return
        if not self._within_caps(s):
            denied_list.append(rel)
            return
        if if_absent and os.path.exists(d):
            # keep the workspace copy; report the path as available so the patch
            # builder keeps tracking it (the caller learns it was skipped)
            granted.append(rel)
            if skipped is not None:
                skipped.append(rel)
            return
        os.makedirs(os.path.dirname(d) or src_root, exist_ok=True)
        # Baseline snapshot FIRST (what we are copying FROM, for a later
        # three-way merge), then back up whatever the workspace currently holds
        # (refresh is destructive by design -- the backup makes it recoverable).
        if base_root:
            self._snapshot_base(s, base_root, rel)
        if backup_dir and not os.path.isdir(d) and os.path.exists(d):
            # Only a FILE copy can be silently overwritten here (a directory
            # grant merges into the existing tree, which copytree already
            # reports per file); back the victim up and say so.
            self._backup_file(d, backup_dir, rel)
            if discarded is not None:
                discarded.append(rel)
        if os.path.isdir(s):
            shutil.copytree(s, d, dirs_exist_ok=True, ignore=self._output_ignored,
                            copy_function=self._safe_copy)
        else:
            self._safe_copy(s, d)
        granted.append(rel)

    # -- deep-access policy ------------------------------------------------
    def _deep_access_policy(self, intent: str) -> Optional[str]:
        """Return the ablation policy that forbids this source-access request.

        ``None`` = allowed (falls through to the allowlist). B1 (deny_deep) and
        B3 (shallow_prompt_only) freeze the ENTIRE deep surface; B2
        (deep_view_only) only forbids ``modify`` while keeping ``view``.
        B4 (disable_shallow) does not appear here -- it gates the shallow
        design surface at the design-tool layer, not the source gate.
        """
        if self.deny_deep:
            return "source_access.deny_deep"
        if self.shallow_prompt_only:
            return "ablation.shallow_prompt_only"
        if self.deep_view_only and intent == "modify":
            return "ablation.deep_view_only"
        return None

    # -- grant -------------------------------------------------------------
    def grant(
        self,
        role: str,
        node_id: Any,
        paths_list: List[str],
        intent: str = "view",
        reason: str = "",
        if_absent: bool = False,
        *,
        seat: str,
    ) -> List[str]:

        """Copy requested repo paths into the role workspace ``src/``.

        Returns the list of actually granted (relative) paths. Denied paths are
        audited but their reason is NOT surfaced to the agent.

        ``if_absent=True`` makes the grant non-destructive: a path whose workspace
        copy already exists is left untouched (it may hold this session's edits or
        deletions) and is reported in ``last_result["skipped"]`` / the audit record.
        Callers that deliberately want a pristine re-copy must NOT pass it.
        """
        policy = self._deep_access_policy(intent)
        if policy is not None:
            # Ablation arm: freeze the deep surface (or just its write side) for
            # the run. Audit FIRST (the denial must be visible in events.jsonl),
            # set last_result (deep tools read it), then raise a dedicated
            # exception the deep tools translate into a TERMINAL do-not-retry
            # message. Deliberately NOT appended to self.grants:
            # granted_paths()/covers() walk the "paths" field of grant records,
            # and a denial must never surface as a grant.
            req = [str(p) for p in (paths_list or [])]
            rec = {
                "type": "source_access_denied",
                "role": role,
                "node_id": str(node_id),
                "paths": req,
                "intent": intent,
                "reason": reason,
                "policy": policy,
                "ts": time.time(),
            }
            self.log_event(rec)
            self.last_result = {"granted": [], "denied": req, "missing": []}
            raise SourceAccessDisabled(
                f"deep source access is disabled by {policy}")
        seat = frozen.assert_seat(role, seat)
        granted: List[str] = []
        denied_list: List[str] = []
        missing: List[str] = []
        skipped: List[str] = []
        # Overwritten workspace copies (a refresh) are backed up, never silently
        # destroyed; the baseline of every copy is snapshotted for a 3-way merge.
        discarded: List[str] = []
        src_root = self.src_dir(role, node_id)
        base_root = self.base_dir(role, node_id)
        backup_dir = None
        if not if_absent:
            backup_dir = os.path.join(self.backup_root(role, node_id),
                                      self._next_backup_seq(role, node_id))
        for raw in paths_list or []:
            rel = str(raw).replace("\\", "/").lstrip("/")
            if not rel or rel == ".":
                denied_list.append(rel or ".")
                continue
            if self.deny_paths and any(fnmatch.fnmatch(rel, pat) for pat in self.deny_paths):
                denied_list.append(rel)
                continue
            if not frozen.is_allowed(role, rel, intent, seat=seat):
                denied_list.append(rel)
                continue
            if frozen.has_glob(rel):
                # expand a glob pattern (e.g. from list_editable) to concrete files
                glob_root = self.repo_dir(rel)
                matches = sorted({
                    os.path.relpath(m, glob_root).replace(os.sep, "/")
                    for m in glob.glob(os.path.join(glob_root, rel), recursive=True)
                })
                if not matches:
                    missing.append(rel)
                    continue
                for m in matches:
                    if not frozen.is_allowed(role, m, intent, seat=seat):
                        denied_list.append(m)
                        continue
                    self._grant_concrete(m, src_root, granted, denied_list, missing,
                                         if_absent=if_absent, skipped=skipped,
                                         base_root=base_root, backup_dir=backup_dir,
                                         discarded=discarded)
            else:
                self._grant_concrete(rel, src_root, granted, denied_list, missing,
                                     if_absent=if_absent, skipped=skipped,
                                     base_root=base_root, backup_dir=backup_dir,
                                     discarded=discarded)

        # P2 (docs/21 §20): normalise DIRECTORY modes BEFORE the readability
        # self-check. Order matters: the check must report what the role can
        # actually read, and a 0700 directory created by the copy under the
        # driver's umask would otherwise be reported as an `access.grant-broken`
        # defect we are able to fix in the same call. The count is recorded so
        # "we had to repair N directories" is a visible fact, not a silent fix.
        dirs_fixed = self.ensure_traversable(src_root)
        rec = {
            "type": "source_access_grant",
            "role": role,
            "node_id": str(node_id),
            "paths": granted,
            # GRANT-TIME SELF-CHECK (issue_checks: access.grant-broken). A grant
            # that "succeeds" while the workspace copy is unreadable is a silent
            # framework defect -- the 2026-10 pilot showed `request_source_access`
            # returning success while `read_file` then said "not a file", which
            # blocked the evaluator's whole answer-bias audit. Verifying HERE, in
            # the same call that made the copy, turns that into a recorded fact
            # instead of an agent's unverifiable complaint.
            "unreadable": self._unreadable_grants(granted, src_root),
            # directories whose mode had to be repaired so the role can enter
            # them (0 on a clean copy; non-zero is a copy-layer fact worth seeing)
            "dirs_traversable": int(dirs_fixed),
            "skipped": skipped,
            "discarded": discarded,
            "backup_dir": backup_dir if discarded else None,
            "denied": denied_list,
            "missing": missing,
            "intent": intent,
            "seat": seat,
            "reason": reason,
            "ts": time.time(),
            "workspace": src_root,
        }
        self.grants.setdefault((role, str(node_id)), []).append(rec)
        self.log_event(rec)
        self.last_result = {"granted": granted, "denied": denied_list,
                            "missing": missing, "skipped": skipped,
                            "discarded": discarded,
                            "backup_dir": backup_dir if discarded else None}
        return granted

    @staticmethod
    def ensure_traversable(root: str, *, mode: int = 0o770) -> int:
        """Make every DIRECTORY under ``root`` enterable by the role. Returns the
        number of directories it had to change.

        WHY (measured 2026-11-22, 3-outer run): ``_safe_copy`` re-asserts FILE
        modes (0o660) but nothing ever touched DIRECTORY modes, and directories
        are created by ``os.makedirs`` under the driver's private umask ``0o077``
        -> 0700 -> a sandboxed role cannot even traverse it. The failure did not
        look like a permission bug at all: the role worker's clean-up walk hit
        one such directory (``gan/components/task/cm``) at exit, raised
        ``PermissionError`` out of a ``finally``, and TWO generations of nine were
        voided as ``planner_failed``.

        Ownership is deliberately untouched (chmod rewrites the ACL mask, never
        the owner) -- the same ruling as the file-mode fix, and the reason 0o770
        is used instead of 0o750: it keeps the group write bit that the inherited
        role ACL entry is masked against (docs/21 §17 / the ACL-mask lesson).

        Best effort by design: a directory we cannot chmod is skipped, because
        this runs inside grant/assembly paths that must not fail over cosmetics.
        """
        fixed = 0
        try:
            targets = [root]
            for dirpath, dirnames, _files in os.walk(root):
                targets.extend(os.path.join(dirpath, name) for name in dirnames)
            for path in targets:
                try:
                    st = os.stat(path)
                    if not stat.S_ISDIR(st.st_mode):
                        continue
                    if stat.S_IMODE(st.st_mode) != mode:
                        os.chmod(path, mode)
                        fixed += 1
                except OSError:
                    continue
        except OSError:
            return fixed
        return fixed

    def _unreadable_grants(self, granted: List[str], src_root: str) -> List[str]:
        """Granted paths that are NOT readable in the workspace right now.

        Best-effort by design (this is an audit fact, never a failure): a path
        is reported when it is absent from the workspace or cannot be opened.
        Directories count as readable when they can be listed.
        """
        bad: List[str] = []
        for rel in granted or []:
            try:
                d = self._safe_join(src_root, rel)
            except ValueError:
                bad.append(rel)
                continue
            try:
                if os.path.isdir(d):
                    os.listdir(d)
                else:
                    with open(d, "rb") as f:
                        f.read(1)
            except Exception:  # noqa: BLE001 -- absence/unreadable == the defect
                bad.append(rel)
        return bad

    def granted_paths(self, role: str, node_id: Any, intent: Optional[str] = None) -> List[str]:
        """Return granted paths, optionally filtered by grant intent."""
        out: List[str] = []
        for rec in self.grants.get((role, str(node_id)), []):
            if intent is not None and rec.get("intent", "view") != intent:
                continue
            out.extend(rec.get("paths", []))
        return out

    def covers(self, role: str, node_id: Any, rel: str) -> bool:
        """True if this session's patch can carry the repo-relative path ``rel``.

        ``build_patch_from_workspace`` (``gan/patch.py``) walks ``granted_paths``
        only, so a NEW file is committable exactly when it -- or one of its ancestor
        directories -- was granted. The **single definition** of that predicate:
        ``register_component`` refuses to register an uncovered new module with it,
        and ``list_components`` reports ``patch_covered`` per orphan so the agent
        learns the same fact *before* the registration is attempted: "file exists
        in the workspace" is not "file reaches the commit".
        """
        rel = str(rel).replace("\\", "/").strip("/")
        if not rel:
            return False
        for g in self.granted_paths(role, node_id, intent="modify") or []:
            g = str(g).replace("\\", "/").rstrip("/")
            if g and (rel == g or rel.startswith(g + "/")):
                return True
        return False

    # -- audit -------------------------------------------------------------
    def log_event(self, event: Dict[str, Any]) -> None:
        from utils import trajectory_log
        trajectory_log.append(paths.events_path(self.output_dir), event)

    # -- parent-owned reads -------------------------------------------------
    def set_trajectory_scope(self, role: str, node_id: Any,
                             generation_ids: Optional[List[Any]]) -> None:
        """Record the generation ids authorized for the active role call.

        The role process supplies only the request; the parent installs this
        scope from the trusted outer-loop call arguments before sending IPC.
        """
        self._trajectory_scopes[(str(role), str(node_id))] = list(generation_ids or [])

    def _serve_traj_query(self, pairs, query: dict, cap: int) -> Dict[str, Any]:
        """Segment-level serving shared by both read tools' ``query`` face
        (docs/19 §12.24, CM-08): the resolved ``(label, path)`` pairs are the
        CALLER's visibility decision — this helper only classifies and
        renders, never widens. Returns a JSON-safe envelope: "index" (the
        raw metadata dict; the child renders it with its filters/offset so
        there is ONE rendering source), "segment" (a fetch's entry),
        "page" (tail/head/grep rendered text), or "error" (loud refusal)."""
        from gan.framework.cm.traj_index import (build_traj_index, grep_page,
                                                 parse_seg_id, segment_entry,
                                                 tail_head_page)
        files = [(p, l) for l, p in pairs if p and os.path.isfile(p)]
        by_label = {l: p for p, l in files}
        labels = [l for l, _p in pairs]
        q = dict(query or {})
        try:
            if q.get("fetch"):
                addr, line_no = parse_seg_id(q["fetch"])
                label = addr.rsplit(":", 1)[0]
                if label not in by_label:
                    if "/" in addr:
                        raise ValueError(
                            f"segment '{q['fetch']}' is not in the visible files")
                    legacy = [l for l in labels
                              if l.rsplit("/", 1)[-1] == label]
                    if len(legacy) != 1:
                        raise ValueError(
                            f"segment '{q['fetch']}' is ambiguous or unknown "
                            f"({len(legacy)} candidate files)")
                    label = legacy[0]
                entry = segment_entry(by_label[label], line_no)
                if entry is None:
                    raise ValueError(f"segment '{q['fetch']}' not found.")
                return {"serve": "segment", "seg_id": f"{label}:{line_no}",
                        "entry": entry}
            if q.get("grep") or q.get("tail") or q.get("head"):
                index = build_traj_index([p for p, _l in files], labels=labels)
                segs = index.get("segments") or []

                def _lookup(seg):
                    p = by_label.get(seg.get("file"))
                    entry = segment_entry(p, seg.get("line_no")) if p else None
                    return entry["text"] if entry else None

                if q.get("grep"):
                    return {"serve": "page",
                            "text": grep_page(segs, _lookup, q["grep"])}
                n = q.get("tail") or q.get("head") or 1
                return {"serve": "page",
                        "text": tail_head_page(segs, _lookup, n=int(n),
                                               tail=bool(q.get("tail")),
                                               max_chars=cap)}
            index = build_traj_index([p for p, _l in files], labels=labels)
            return {"serve": "index", "index": index}
        except ValueError as e:
            return {"serve": "error", "text": f"Error: {e}"}

    def read_trajectory(self, role: str, node_id: Any, genid: Any,
                        max_chars: int, *, seat: str,
                        query: Optional[Dict[str, Any]] = None) -> Any:
        from gan.framework.trajectory import TRAJ_RENDER_MAX_CHARS, read
        allowed = self._trajectory_scopes.get((str(role), str(node_id)), [])
        if str(genid) not in {str(g) for g in allowed}:
            raise PermissionError("generation is not visible to this role session")
        # Ceiling 120000 = per-request cap under pagination (docs/17 §15.1's
        # temporary mitigation promoted by §12.24: pages walk the file, the
        # ceiling bounds ONE response, never the whole read).
        if query:
            from gan.framework import trajectory as traj
            path = traj._session_file(self.output_dir, genid, "task")
            label = f"{genid}/{os.path.basename(path or '')}"
            return self._serve_traj_query([(label, path)], query,
                                          min(int(max_chars),
                                              TRAJ_RENDER_MAX_CHARS))
        return read(self.output_dir, genid,
                    max_chars=min(int(max_chars), TRAJ_RENDER_MAX_CHARS),
                    role="task")

    # -- own-session face: ONE declared set, validated here ---------------
    @staticmethod
    def _node_own_session_scope(node_id: Any) -> tuple:
        """``(label, seat, outer_int)`` from the framework-built node id.

        ``outer_<label>__<seat>`` where the label is the instance-derived
        trajectory label (``2`` main, ``2_eval`` for an eval-round instance).
        The broker re-derives the SAME declaration ``base_role`` stamps onto
        the AccessContext (``declared_session_outers``), so what is declared
        and what is served cannot drift."""
        node = str(node_id)
        core, _sep, node_seat = node.partition("__")
        if not core.startswith("outer_") or not node_seat:
            raise PermissionError(
                "own-session reads require an outer_<label>__<seat> node id")
        label = core[len("outer_"):]
        digits = label.split("_", 1)[0]
        outer_int = int(digits) if digits.isdigit() else None
        return label, node_seat, outer_int

    def _allow_declared_outer(self, node_id: Any, outer: Any, *, seat: str) -> str:
        """Validate a requested own-session outer against the DECLARATION.

        Replaces the old "seat == self_improve and outer == node outer" rule:
        every seat may read the outers the framework declared for it (plan/
        evaluate: its own; self seat: this outer + the previous), and nothing
        else (docs/19 §12.11/§12.12 F2)."""
        from gan.framework.trajectory import declared_session_outers
        label, node_seat, outer_int = self._node_own_session_scope(node_id)
        if str(seat) != node_seat:
            raise PermissionError(
                f"seat {seat!r} does not match this session ({node_seat!r})")
        declared = declared_session_outers(node_seat, label, outer_int)
        if not declared or str(outer) not in {str(x) for x in declared}:
            raise PermissionError(
                f"outer {outer!r} is not visible to this session "
                f"(declared: {sorted(str(x) for x in (declared or ()))})")
        return node_seat

    def read_session_trajectory(self, role: str, node_id: Any, outer: Any,
                                genid: Any, max_chars: int, *, seat: str,
                                query: Optional[Dict[str, Any]] = None) -> Any:
        from gan.framework.trajectory import (TRAJ_RENDER_MAX_CHARS,
                                              read_session, session_universe)
        node_seat = self._allow_declared_outer(node_id, outer, seat=seat)
        if query:
            pairs = session_universe(self.output_dir, role, outer,
                                     extra_outers=[], seat=node_seat)
            if genid is not None:
                want = str(genid)
                pairs = [(l, p) for l, p in pairs
                         if l.split("/")[0] == want
                         or (l.split("/")[0].startswith("outer_")
                             and l.split("/")[1:2] == [want])]
            return self._serve_traj_query(pairs, query,
                                          min(int(max_chars),
                                              TRAJ_RENDER_MAX_CHARS))
        return read_session(self.output_dir, outer, genid, role,
                            min(int(max_chars), TRAJ_RENDER_MAX_CHARS),
                            seat=node_seat)

    def session_trajectory_index(self, role: str, node_id: Any, outer: Any,
                                 *, seat: str) -> List[Dict[str, Any]]:
        from gan.framework.trajectory import outer_session_index
        node_seat = self._allow_declared_outer(node_id, outer, seat=seat)
        return outer_session_index(self.output_dir, outer, role, seat=node_seat)

    def check_patch(self, patch: str, *, role: str, seat: str) -> Tuple[bool, str]:
        """Dry-run a session's patch against the repo that OWNS its files.

        ``repo_root`` is the composed view in split layout (docs/12): it carries
        every file but no git metadata, and ``code_repo.check_patch`` starts by
        reading HEAD, so validating there raises ``RepoIntegrityError`` — a
        deliberate run-killer, which made the split layout unable to accept any
        patch (docs/20 §8). The AUTHORITY for a patch is the owner repo
        (``RepoRoots.repo_dir``), never the derived view.

        A seat's write allowlist lives inside exactly ONE owner
        (``frozen.SEAT_WRITE``: plan -> task source, self_improve -> role
        sources), so a patch spanning two owners is a contract violation and is
        refused here instead of being validated against the wrong tree. An empty
        patch keeps the legacy target (nothing to validate anyway).
        """
        from gan.framework import code_repo
        files = code_repo.changed_files(patch) if (patch or "").strip() else []
        owners = {self.repo_dir(rel) for rel in files} if files else {self.repo_root}
        if len(owners) > 1:
            return False, ("patch spans repository owners: "
                           + ", ".join(sorted(str(o) for o in owners)))
        return code_repo.check_patch(owners.pop(), patch, role=role, seat=seat)

    def build_patch(self, role: str, node_id: Any, *, seat: str,
                    report: Optional[Dict[str, Any]] = None) -> str:
        """Build the session's patch; ``report`` (optional) receives the
        three-way-merge / conflict facts so a caller can turn a refusal into an
        actionable message instead of an unexplained empty patch."""
        from gan.patch import build_patch_from_workspace
        facts: Dict[str, Any] = {}
        try:
            patch = build_patch_from_workspace(self, role, node_id, report=facts)
        finally:
            # Three-way merges against a moved baseline and genuine conflicts are
            # commit-time FACTS: keep them on the broker (audit) instead of
            # widening the role-result contract, which is validated by exact
            # field set across the process boundary.
            self.last_patch_report = facts
        if report is not None:
            report.update(facts)
        if facts.get("merged") or facts.get("conflicts"):
            conflicts = facts.get("conflicts") or []
            self.log_event({
                "type": "patch_baseline_drift", "role": role, "node_id": str(node_id),
                "merged": facts.get("merged") or [],
                # markers are the only human-readable trace of a same-region
                # clash (the patch itself is refused, never written corrupt)
                "conflicts": [{"path": (c or {}).get("path"),
                               "markers": str((c or {}).get("markers") or "")[:400]}
                              for c in conflicts],
                "patch_refused": bool(conflicts),
                "ts": time.time(),
            })
        return patch

    def editable_paths(self, role: str, node_id: Any, cap: int = 300, *,
                       seat: str) -> Dict[str, List[str]]:
        from gan.framework import frozen
        limit = max(1, min(int(cap), 1000))
        return {
            "read_files": frozen.expand_roots(self.repo_root,
                                               frozen.read_roots(role), cap=limit),
            "write_files": frozen.expand_roots(
                self.repo_root, frozen.write_roots(role, seat), cap=limit),
        }
