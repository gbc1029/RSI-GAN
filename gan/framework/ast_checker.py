"""Small static policy checker for agent-authored Python tools.

This is deliberately conservative and import-free: source is parsed with ``ast``
and suspicious capability calls are reported before an agent patch is committed
or a tool is loaded. Framework-owned plumbing is exempt because it is not an
agent-authored artifact (and is separately protected by the frozen allowlist).
"""
from __future__ import annotations

import ast
import os
from pathlib import PurePosixPath
from typing import List, Optional


_WRITE_MODES = {"w", "wb", "wt", "a", "ab", "at", "x", "xb", "xt", "w+", "w+b", "wb+", "a+", "a+b", "ab+", "x+", "x+b", "xb+", "r+", "r+b", "rb+"}

# B46 step-1 gate: modules whose import in AGENT-OWNED source is the ledger
# forgery face (their write entry points already require a per-run WriterToken,
# see gan/framework/ledger.py). An import alone is refused on the registry path
# (loader unsafe-capability family) and at the commit gate -- there is currently
# NO legitimate use in any agent-writable surface; the legitimate importers
# (gan/build.py, gan/roles/base_role.py, gan/registries/loader.py,
# gan/driver.py) sit outside every seat's write roots and are never checked.
# Heuristic by construction: ``from gan.design import store``-style package
# attribute access and importlib indirection are invisible here.
_GUARDED_WRITER_MODULES = ("gan.framework.scores", "gan.design.store",
                           "gan.framework.checkpoint")


def framework_owned(relpath: str) -> bool:
    """Whether *relpath* is frozen framework plumbing rather than agent code."""
    p = PurePosixPath(str(relpath).replace(os.sep, "/")).as_posix().lstrip("./")
    if "/gan/framework/" in p:
        p = p[p.index("gan/framework/"):]
    elif "/gan/tools/" in p:
        p = p[p.index("gan/tools/"):]
    return (p.startswith("gan/framework/") or p.startswith("gan/tools/design/")
            or p.startswith("gan/tools/deep/") or p.startswith("gan/tools/work/common/")
            or p == "gan/tools/assembly.py")


def _const_string(node: ast.AST) -> Optional[str]:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


class _Checker(ast.NodeVisitor):
    def __init__(self) -> None:
        self.issues: List[str] = []
        # The per-category flags below come from the SAME visit as ``issues``,
        # so the advisory report and the reject gate cannot drift apart.
        self.observed = {"mutating": False, "subprocess": False, "dynamic_exec": False,
                         "ledger_writer": False}

    def _guarded_writer_import(self, module: Optional[str]) -> bool:
        if not module:
            return False
        return any(module == m or module.startswith(m + ".")
                   for m in _GUARDED_WRITER_MODULES)

    def _issue(self, node: ast.AST, text: str, category: Optional[str] = None) -> None:
        self.issues.append(f"line {getattr(node, 'lineno', '?')}: {text}")
        if category:
            self.observed[category] = True

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name == "subprocess" or alias.name.startswith("subprocess."):
                self._issue(node, "subprocess import", "subprocess")
            elif self._guarded_writer_import(alias.name):
                self._issue(node, f"guarded ledger writer import: {alias.name} "
                                  f"(write via the framework run token only)",
                            "ledger_writer")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "subprocess" or (node.module or "").startswith("subprocess."):
            self._issue(node, "subprocess import", "subprocess")
        elif self._guarded_writer_import(node.module):
            self._issue(node, f"guarded ledger writer import: {node.module} "
                              f"(write via the framework run token only)",
                        "ledger_writer")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        fn = node.func
        name = fn.id if isinstance(fn, ast.Name) else None
        attr = fn.attr if isinstance(fn, ast.Attribute) else None
        root = fn.value.id if isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) else None
        if name in {"eval", "exec"}:
            self._issue(node, f"dynamic execution: {name}()", "dynamic_exec")
        elif root == "subprocess" or name in {"Popen", "run", "call", "check_call", "check_output"}:
            self._issue(node, "subprocess execution", "subprocess")
        elif attr in {"write_text", "write_bytes"}:
            self._issue(node, f"raw file write: .{attr}()", "mutating")
        elif name in {"open", "io_open"}:
            mode = _const_string(node.args[1]) if len(node.args) > 1 else None
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode = _const_string(kw.value)
            if mode is None or mode in _WRITE_MODES:
                if mode is None:
                    # open() defaults to read-only; this is an explicit exemption.
                    pass
                else:
                    self._issue(node, f"raw file write: open(mode={mode!r})", "mutating")
        elif root in {"os", "pathlib", "Path"} and attr in {"open", "write_text", "write_bytes"}:
            self._issue(node, f"raw file write: {root}.{attr}()", "mutating")
        self.generic_visit(node)


def check_source(text: str, relpath: str = "") -> List[str]:
    """Return policy violations in Python source; empty means allowed."""
    if framework_owned(relpath):
        return []
    try:
        tree = ast.parse(text, filename=relpath or "<source>")
    except SyntaxError as exc:
        return [f"unparseable: {exc}"]
    checker = _Checker()
    checker.visit(tree)
    return checker.issues


def check_file(path: str, relpath: str = "") -> List[str]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return check_source(fh.read(), relpath or path)
    except OSError as exc:
        return [f"unreadable: {exc}"]


def policy_reason(path: str, relpath: str = "") -> Optional[str]:
    issues = check_file(path, relpath)
    return "; ".join(issues[:4]) if issues else None


def check_source_report(text: str, relpath: str = "") -> dict:
    """Advisory: structured observed-capability profile of tool source.

    The SAME static judgments the commit/load gate makes, exposed as a per-tool
    report field instead of a reject decision -- it exists because
    ``tool_info()`` descriptions are self-reported and the gate outcome never
    reaches the agent's tool-selection view. Heuristic by construction:
    dynamic dispatch, ctypes and runtime-generated code are invisible, so the
    flags are observations about the committed bytes, not promises about runs.

    ``framework_owned`` sources are not profiled (not agent artifacts; the gate
    already fail-fasts on them).
    """
    out = {"observed_mutating": False, "observed_subprocess": False,
           "observed_dynamic_exec": False, "observed_ledger_writer": False,
           "findings": [], "framework_owned": False}
    if framework_owned(relpath):
        out["framework_owned"] = True
        return out
    try:
        tree = ast.parse(text, filename=relpath or "<source>")
    except SyntaxError as exc:
        out["findings"] = [f"unparseable: {exc}"]
        return out
    checker = _Checker()
    checker.visit(tree)
    out["findings"] = list(checker.issues)
    out["observed_mutating"] = checker.observed["mutating"]
    out["observed_subprocess"] = checker.observed["subprocess"]
    out["observed_dynamic_exec"] = checker.observed["dynamic_exec"]
    out["observed_ledger_writer"] = checker.observed["ledger_writer"]
    return out


def check_file_report(path: str, relpath: str = "") -> dict:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return check_source_report(fh.read(), relpath or path)
    except OSError as exc:
        return {"observed_mutating": False, "observed_subprocess": False,
                "observed_dynamic_exec": False, "observed_ledger_writer": False,
                "findings": [f"unreadable: {exc}"],
                "framework_owned": False}


def validate_files(code_root: str, rel_files) -> List[str]:
    """Check changed Python files, returning ``path: issue`` strings.

    A changed path that no longer EXISTS under ``code_root`` is a file the patch
    just DELETED. Absence is the patch's own effect, not an unreadable artifact:
    there is no source left to police, and the deletion itself is judged by the
    registry gate (``code_repo._registry_worsened``), which is the component that
    knows a removal must also drop its entry. Reading it anyway turned every
    sanctioned deep delete into ``unreadable: [Errno 2]`` -> "unsafe capability"
    -> a DETERMINISTIC refusal, so the retry loop replayed the same wall and the
    session's edits were dropped as ``deep_edit_dropped{phase: exhausted}``
    (measured 2026-11-28, run `a0_full_1128a` gen_3: 13 x unregister_component,
    refusal named ``gan/components/task/skills/bash.py`` while that file was
    still present in the committed tree -- i.e. the patch had deleted it).

    A path that EXISTS but cannot be READ still refuses through ``check_file`` --
    that case is a real unreadable agent artifact, not a deletion.
    """
    out: List[str] = []
    for rel in rel_files:
        rel = str(rel).replace("\\", "/")
        if not rel.endswith(".py"):
            continue
        full = os.path.join(code_root, rel)
        if not os.path.exists(full):
            continue
        issues = check_file(full, rel)
        out.extend(f"{rel}: {issue}" for issue in issues)
    return out
