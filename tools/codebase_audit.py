"""Read-only, reproducible LFV source inventory. Never imports the application.

Usage: python tools/codebase_audit.py [git-ref ...]
Counts physical lines (including blanks and comments) in tracked UTF-8
Python, HTML, CSS and JavaScript files. Tests and audit tooling are separate.
"""
import ast
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import PurePosixPath
import subprocess
import sys


BASELINE = "32fe912311e6c74158fd4ee451226ac870a22edb"
EXTENSIONS = {".py", ".html", ".css", ".js"}


def git(*args):
    return subprocess.check_output(["git", *args])


def category(path):
    if path.startswith("tests/"):
        return "tests"
    if path.startswith("tools/"):
        return "tools"
    if path.startswith("dca_rebuild/"):
        return "rebuilt_application"
    if path.startswith(("templates/", "static/")) or path == "app.py":
        return "legacy_application"
    return "other_source"


def inventory(ref):
    commit = git("rev-parse", ref).decode().strip()
    entries = git("ls-tree", "-r", "-z", "--long", commit).split(b"\0")
    totals = defaultdict(Counter)
    by_extension = defaultdict(Counter)
    duplicates = defaultdict(list)
    legacy_imports = []
    repeated_functions = {}
    parse_errors = []
    source_sizes = []
    tracked_files = tracked_bytes = 0
    for entry in entries:
        if not entry:
            continue
        meta, raw_path = entry.split(b"\t", 1)
        mode, kind, sha, size = meta.decode().split()
        if kind != "blob":
            continue
        path = raw_path.decode("utf-8", errors="surrogateescape")
        size = int(size)
        tracked_files += 1
        tracked_bytes += size
        ext = PurePosixPath(path).suffix.lower()
        if ext not in EXTENSIONS:
            continue
        raw = git("cat-file", "blob", sha)
        source = raw.decode("utf-8-sig")
        lines = source.splitlines()
        metrics = dict(files=1, bytes=len(raw), physical_lines=len(lines),
                       nonblank_lines=sum(bool(line.strip()) for line in lines))
        totals[category(path)].update(metrics)
        by_extension[ext].update(metrics)
        source_sizes.append((len(lines), path))
        if raw:
            duplicates[hashlib.sha256(raw).hexdigest()].append(path)
        if ext != ".py":
            continue
        try:
            tree = ast.parse(source, filename=path)
        except SyntaxError as exc:
            parse_errors.append({"path": path, "line": exc.lineno})
            continue
        names = defaultdict(list)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names[node.name].append(node.lineno)
        repeated = {name: positions for name, positions in names.items() if len(positions) > 1}
        if repeated:
            repeated_functions[path] = repeated
        if path == "app.py":
            continue
        for node in ast.walk(tree):
            direct = isinstance(node, ast.Import) and any(a.name == "app" for a in node.names)
            direct = direct or (isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "app")
            if direct:
                legacy_imports.append({"path": path, "line": node.lineno})
    return {
        "commit": commit,
        "tracked_files": tracked_files,
        "tracked_bytes": tracked_bytes,
        "source_totals": dict(sum(totals.values(), Counter())),
        "by_area": {key: dict(value) for key, value in sorted(totals.items())},
        "by_extension": {key: dict(value) for key, value in sorted(by_extension.items())},
        "largest_source_files": [{"path": p, "physical_lines": n} for n, p in sorted(source_sizes, reverse=True)[:15]],
        "identical_nonempty_source_groups": sorted(sorted(paths) for paths in duplicates.values() if len(paths) > 1),
        "repeated_top_level_functions": repeated_functions,
        "direct_legacy_app_imports": legacy_imports,
        "python_parse_errors": parse_errors,
        "limitations": "Direct imports and top-level redefinitions are candidates, not proof of dead code. Dynamic imports, registrations, templates and deployment references require review."
    }


if __name__ == "__main__":
    print(json.dumps([inventory(ref) for ref in (sys.argv[1:] or [BASELINE, "HEAD"])], indent=2))
