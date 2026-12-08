"""DGM-H-only filesystem patch lineage. Never writes Git metadata."""
from pathlib import Path
import difflib
import os

IGNORE = {".git", ".env", "__pycache__", "outputs", "work", "tests", ".pytest_cache", ".mypy_cache"}
FROZEN = ("domains/", "proofgrader/")
CONTROL_FILES = {"scripts/dgmh/imo_runtime.py", "scripts/dgmh/imo_snapshot.py",
                 "scripts/dgmh/run_imo_baseline.py", "scripts/dgmh/run_snapshot_meta.py",
                 "scripts/dgmh/Dockerfile.imo"}


def frozen(rel):
    return rel.startswith(FROZEN) or rel in CONTROL_FILES


def snapshot(root):
    root = Path(root)
    result = {}
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in IGNORE and not d.startswith("venv")
                         and not (Path(folder)/d).is_symlink())
        for name in sorted(files):
            p = Path(folder)/name
            rel = p.relative_to(root).as_posix()
            if name in IGNORE or name.endswith((".pyc", ".log")) or p.is_symlink() or frozen(rel):
                continue
            result[rel] = p.read_bytes()
    return result


def patch_between(before, after):
    lines = []
    for rel in sorted(set(before) | set(after)):
        if before.get(rel) == after.get(rel):
            continue
        a, b = before.get(rel,b""), after.get(rel,b"")
        if b"\x00" in a or b"\x00" in b:
            raise ValueError("binary changes are not supported in the DGM-H snapshot pilot: " + rel)
        old, new = a.decode("utf-8").splitlines(keepends=True), b.decode("utf-8").splitlines(keepends=True)
        lines.append("diff --git a/" + rel + " b/" + rel + "\n")
        for line in difflib.unified_diff(old,new,fromfile="a/"+rel if rel in before else "/dev/null",
                                        tofile="b/"+rel if rel in after else "/dev/null"):
            lines.append(line if line.endswith("\n") else line+"\n\\ No newline at end of file\n")
    return "".join(lines)
