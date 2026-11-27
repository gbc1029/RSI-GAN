"""Single source of truth for the source-access boundary (FRAMEWORK, frozen).

Policy is an **allowlist by role** (everything not listed is frozen by default).
We intentionally do NOT maintain a "frozen directory" list: the accessible /
modifiable surface is far smaller than the repo, so it is safer and less
error-prone to declare only what MAY be read/written.

- ``task``      : no source access at all (it may only call its own tools).
- ``planner``   : read + write the task source (t) and its own source (p).
- ``evaluator`` : read the task source (t, read-only, for cheating/rule checks)
                  + read/write its own source (e).

The gate (``gan/framework/access.py``) enforces this; requested paths outside the
role's roots are denied. The complement (the trust anchor, e.g. ``gan/framework``,
``agent/llm*.py``, ``agent/base_agent.py``, ``domains/harness.py``,
``domains/task_worker.py``, ``domains/report.py``, design operators/plumbing) is
therefore frozen implicitly.

Plumbing tools (``gan/tools/design``, ``gan/tools/deep``, ``gan/tools/work/common``)
and ``gan/framework/*`` are NOT in any role's roots -> not modifiable.
"""
from __future__ import annotations

import fnmatch
import glob as _glob
import os
from typing import Dict, List

# --- path sets -------------------------------------------------------------
TASK_SOURCE: List[str] = [
    "task_agent.py",
    "gan/components/task/**",
    "gan/registries/task.json",
    "gan/design/schema_ext/task.json",
]

PLANNER_SELF: List[str] = [
    "gan/roles/planner.py",
    "gan/roles/proof_rules.py",
    "gan/tools/work/planner/**",
    "gan/components/planner/**",
    "gan/registries/planner.json",
    # NOTE: gan/design/seeds/*.md is deliberately in NO role's set. Seeds are
    # the framework-owned FACTORY DEFAULTS (gen-0 only; an existing design
    # config is authoritative and never re-seeded) -- run-invariant, so the
    # set_prompt "restore the seed" exemption cannot be moved from inside a
    # session. The agent-facing seed projection is get_config's `seed` field.
    "gan/design/schema_ext/planner.json",
]

EVALUATOR_SELF: List[str] = [
    "gan/roles/evaluator.py",
    "gan/tools/work/evaluator/**",
    "gan/components/evaluator/**",
    "gan/registries/evaluator.json",
    "gan/design/schema_ext/evaluator.json",
]

# Seat-specific write roots.  Reads remain role-wide; only writes are narrowed.
# There is deliberately NO fallback seat: an unknown (role, seat) pair raises
# (``assert_seat``) instead of widening to a union, because role/seat are supplied
# by framework code (never by the agent), so an illegal pair is a bug and a silent
# widening would grant more than the session asked for.
SEAT_WRITE: Dict[str, Dict[str, List[str]]] = {
    "planner": {
        "plan": TASK_SOURCE,
        "self_improve": PLANNER_SELF,
    },
    "evaluator": {
        "evaluate": [],
        "author": [],
        "self_improve": EVALUATOR_SELF,
    },
    "task": {"task": []},
}


def legal_seats(role: str) -> List[str]:
    """Sorted seats a session of ``role`` may declare (empty list = unknown role)."""
    return sorted(SEAT_WRITE.get(role, {}))


def assert_seat(role: str, seat: str) -> str:
    """Validate a (role, seat) pair and return the normalised seat.

    Raises ``ValueError`` for anything not in ``SEAT_WRITE``.  There is no
    fallback by design: an illegal seat means a framework bug, and silently
    widening it to the role's union would grant more than the session asked for.
    """
    s = str(seat or "")
    if s not in SEAT_WRITE.get(role, {}):
        raise ValueError(
            f"illegal session seat {seat!r} for role {role!r}; "
            f"legal seats: {legal_seats(role) or '(unknown role)'}")
    return s

# role -> {"read": [...], "write": [...]}
ACCESS: Dict[str, Dict[str, List[str]]] = {
    "task": {"read": [], "write": []},
    "planner": {"read": TASK_SOURCE + PLANNER_SELF,
                "write": TASK_SOURCE + PLANNER_SELF},
    "evaluator": {"read": TASK_SOURCE + EVALUATOR_SELF,
                  "write": EVALUATOR_SELF},
}

# Explicit trust anchor. NOT part of the ACCESS allowlist (no role lists it), but
# enforced as an extra deny filter in is_allowed() below and passed to the broker
# as the runtime deny list (deny_paths()). Currently redundant (defence-in-depth):
# none of these paths appear in any role's roots.
TRUST_ANCHOR: List[str] = [
    "gan/framework/*",
    "agent/llm.py",
    "agent/llm_withtools.py",
    "agent/base_agent.py",
    "domains/harness.py",
    "domains/task_worker.py",
    "domains/report.py",
]


def _norm(rel: str) -> str:
    return str(rel).replace("\\", "/").lstrip("/")


def _matches(rel: str, roots: List[str]) -> bool:
    rel = _norm(rel)
    for pat in roots:
        if fnmatch.fnmatch(rel, pat):
            return True
        # allow a glob root like "gan/components/**" to match the dir itself
        if pat.endswith("/**") and fnmatch.fnmatch(rel, pat[:-3]):
            return True
    return False


def read_roots(role: str) -> List[str]:
    return list(ACCESS.get(role, {}).get("read", []))


def write_roots(role: str, seat: str) -> List[str]:
    """Seat-specific write roots (validated; no fallback -- see ``assert_seat``)."""
    return list(SEAT_WRITE[role][assert_seat(role, seat)])


def any_seat_roots(role: str) -> List[str]:
    """Union of ``role``'s write roots over every seat -- a CLASSIFICATION query.

    Only for "which role could own this path" questions (assembly attribution).
    Never use it for authorization: the union is deliberately wider than any
    single session may write.
    """
    out: List[str] = []
    for roots in SEAT_WRITE.get(role, {}).values():
        for r in roots:
            if r not in out:
                out.append(r)
    return out


def is_allowed(role: str, rel: str, intent: str = "view", *, seat: str) -> bool:
    """Allowlist check for ONE session.

    Reads stay role-wide; modifying requests use the seat-specific write roots.
    ``seat`` is required and validated (no fallback) -- see ``assert_seat``.
    """
    seat = assert_seat(role, seat)
    if not rel:
        return False
    raw = str(rel).replace("\\", "/")
    if raw.startswith("/") or any(part == ".." for part in raw.split("/")):
        return False
    rel = raw
    roots = read_roots(role) if intent == "view" else write_roots(role, seat)
    if not _matches(rel, roots):
        return False
    return not _matches(rel, TRUST_ANCHOR)


def any_seat_allows(role: str, rel: str) -> bool:
    """CLASSIFICATION query: could ANY seat of ``role`` modify ``rel``?

    Mirrors ``is_allowed(intent="modify")`` against the seat union; used by the
    assembly to attribute an always-on path to a role. It is NOT an authorization
    check -- authorization always goes through ``is_allowed`` with a real seat.
    """
    if not rel:
        return False
    raw = str(rel).replace("\\", "/")
    if raw.startswith("/") or any(part == ".." for part in raw.split("/")):
        return False
    if not _matches(raw, any_seat_roots(role)):
        return False
    return not _matches(raw, TRUST_ANCHOR)


def has_glob(rel: str) -> bool:
    return any(ch in str(rel) for ch in "*?[")


def expand_roots(root_dir: str, roots: List[str], cap: int = 500) -> List[str]:
    """Expand allowlist globs to concrete existing files under ``root_dir``.

    Used by ``list_editable`` so agents can request real paths instead of
    echoing glob patterns back (which the gate treats as literal paths).
    """
    out: List[str] = []
    seen = set()
    for pat in roots:
        for m in _glob.glob(os.path.join(root_dir, pat), recursive=True):
            if not os.path.isfile(m):
                continue
            rel = os.path.relpath(m, root_dir).replace(os.sep, "/")
            # Compiled caches are not editable/readable source -- offering them
            # (or granting/patch-diffing them) is noise the agent must never see.
            if "/__pycache__/" in f"/{rel}" or rel.endswith((".pyc", ".pyo")):
                continue
            if rel not in seen:
                seen.add(rel)
                out.append(rel)
                if len(out) >= cap:
                    return out
    return out


# -- back-compat ------------------------------------------------------------
# Isolation of the archive / supernode records from role access (docs/14 §5.3):
# they live under output_dir/ckpt (never inside a code repo), and this deny is
# defence-in-depth should a future grant surface ever include output_dir.
_ARCHIVE_DENY = ("ckpt/**",)


def deny_paths() -> List[str]:
    """Read-only view of the explicit trust anchor (``TRUST_ANCHOR``).

    ``build.py`` passes it to ``AccessBroker(deny_paths=...)`` as the broker's
    runtime deny list, and ``is_allowed`` enforces it directly. Currently
    redundant with the role roots (defence-in-depth). The archive/supernode
    records (``ckpt/**``) are additionally denied as an isolation backstop
    (docs/14 §5.3).
    """
    return list(TRUST_ANCHOR) + list(_ARCHIVE_DENY)


def is_frozen(rel_path: str) -> bool:
    return _matches(rel_path, TRUST_ANCHOR)
