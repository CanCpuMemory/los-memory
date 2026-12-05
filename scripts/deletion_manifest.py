#!/usr/bin/env python3
"""Build a consumer manifest for every `memory_tool` module.

The point is not "which files look unused" — it is "who is allowed to break when
this module disappears". For each module the manifest records:

  * runtime reachability from real entry points (console script, `python -m`
    entry points named in the docs, and imports made by `scripts/`);
  * test files that import it (a module only its tests use is not runtime);
  * docs that name it;
  * explicit deprecation (the approval migration surface).

Classification (mutually exclusive, first match wins):
  deprecated | runtime | tests_only | documented_only | unreferenced

Only `unreferenced` is a *safe* deletion candidate; `tests_only` and
`documented_only` are decisions, not findings. Static reachability cannot prove
an external consumer does not exist, so this manifest never deletes anything.

Usage:
  python scripts/deletion_manifest.py [--json] [--out PATH] [--self-test]
Exit codes: 0 report / 1 self-test failure / 2 bad input.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

PACKAGE = "memory_tool"
DEPRECATED_MARKERS = ("migrate_out/approval",)
DEPRECATED_NAMES = {
    "memory_tool.approval_api",
    "memory_tool.approval_store",
    "memory_tool.approval_events",
    "memory_tool.approval_security",
    "memory_tool.cli_approval",
}
DOC_GLOBS = ("README.md", "AGENTS.md", "docs/**/*.md")
ENTRY_RE = re.compile(r"python3?\s+-m\s+(memory_tool(?:\.[A-Za-z0-9_]+)+)")


def module_name(path: Path, root: Path) -> str:
    # path is root/memory_tool/...; strip the package directory once, then add
    # the package name back (a first version prepended it twice, which made every
    # root lookup fail and mislabelled the whole tree).
    relative = path.relative_to(root / PACKAGE).with_suffix("")
    parts = list(relative.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join([PACKAGE, *parts])


def collect_modules(root: Path) -> dict[str, dict]:
    modules: dict[str, dict] = {}
    for path in sorted((root / PACKAGE).rglob("*.py")):
        name = module_name(path, root)
        modules[name] = {
            "path": str(path.relative_to(root)),
            "loc": sum(1 for _ in path.open(encoding="utf-8", errors="replace")),
            "imports": set(),
        }
    return modules


def resolve_target(name: str, modules: dict[str, dict]) -> str | None:
    """Map an imported name to the longest known module prefix."""
    candidate = name
    while candidate:
        if candidate in modules:
            return candidate
        if "." not in candidate:
            return None
        candidate = candidate.rsplit(".", 1)[0]
    return None


def imports_of(path: Path, name: str, modules: dict[str, dict]) -> set[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return set()
    # The extension registry imports its modules by string (`__import__(...)`);
    # a purely static graph would call every extension dead. String module names
    # are only trusted in a file that actually holds that registry.
    dynamic_strings = "_EXTENSION_REGISTRY" in text
    # A package's relative imports resolve against the package itself; resolving
    # them against its parent (as a plain module would) silently detaches every
    # `__init__.py` child (found when the extension children looked unreferenced).
    package = name if path.name == "__init__.py" else (name.rsplit(".", 1)[0] if "." in name else "")
    package_parts = package.split(".") if package else []
    found: set[str] = set()

    def add(target: str) -> None:
        resolved = resolve_target(target, modules)
        if resolved is not None and resolved != name:
            found.add(resolved)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                base = list(package_parts)
                if node.level > 1:
                    base = base[: len(base) - (node.level - 1)]
                target = ".".join([*base, node.module]) if node.module else ".".join(base)
                add(target)
                if node.module is None:
                    for alias in node.names:
                        if f"{target}.{alias.name}" in modules:
                            add(f"{target}.{alias.name}")
            elif node.module:
                add(node.module)
        elif isinstance(node, ast.Call):
            func = node.func
            fname = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
            if (
                fname in ("__import__", "import_module")
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                add(node.args[0].value)
        elif dynamic_strings and isinstance(node, ast.Constant) and isinstance(node.value, str):
            if node.value.startswith(PACKAGE + "."):
                add(node.value)
    return found


def build_graph(modules: dict[str, dict], root: Path) -> None:
    for name, info in modules.items():
        info["imports"] = imports_of(root / info["path"], name, modules)


def imports_from_dir(directory: Path, modules: dict[str, dict]) -> set[str]:
    roots: set[str] = set()
    for path in sorted(directory.glob("*.py")):
        tree_text = path.read_text(encoding="utf-8", errors="replace")
        try:
            tree = ast.parse(tree_text)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith(PACKAGE):
                        resolved = resolve_target(alias.name, modules)
                        if resolved:
                            roots.add(resolved)
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.startswith(PACKAGE):
                resolved = resolve_target(node.module, modules)
                if resolved:
                    roots.add(resolved)
    return roots


def docs_text(root: Path) -> str:
    chunks = []
    for pattern in DOC_GLOBS:
        for path in root.glob(pattern):
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))
    return "\n".join(chunks)


def doc_entry_roots(text: str, modules: dict[str, dict]) -> set[str]:
    roots = set()
    for match in ENTRY_RE.finditer(text):
        resolved = resolve_target(match.group(1), modules)
        if resolved:
            roots.add(resolved)
    return roots


def test_references(root: Path, modules: dict[str, dict]) -> dict[str, int]:
    refs: dict[str, int] = {}
    for path in sorted((root / "tests").rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        seen = set()
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for imported in names:
                if imported.startswith(PACKAGE):
                    resolved = resolve_target(imported, modules)
                    if resolved:
                        seen.add(resolved)
        for name in seen:
            refs[name] = refs.get(name, 0) + 1
    return refs


def doc_references(text: str, modules: dict[str, dict]) -> dict[str, int]:
    refs = {}
    for name, info in modules.items():
        basename = Path(info["path"]).name
        needles = (name, info["path"])
        # Documented hooks are named by file (e.g. MEMORY_LLM_HOOK=...summarize_hook.py);
        # counting only the dotted module name would call them unreferenced.
        if basename != "__init__.py":
            needles = (*needles, basename)
        count = sum(1 for needle in needles if needle in text)
        if count:
            refs[name] = count
    return refs


def reachable(graph: dict[str, set[str]], roots: set[str]) -> set[str]:
    seen: set[str] = set()
    stack = [name for name in roots if name in graph]
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        stack.extend(graph.get(name, ()))
    return seen


def classify(
    modules: dict[str, dict],
    graph: dict[str, set[str]],
    roots: set[str],
    tests: dict[str, int],
    docs: dict[str, int],
) -> dict[str, str]:
    runtime = reachable(graph, roots)
    out = {}
    for name in modules:
        if name in DEPRECATED_NAMES or any(marker in modules[name]["path"] for marker in DEPRECATED_MARKERS):
            out[name] = "deprecated"
        elif name in runtime:
            out[name] = "runtime"
        elif tests.get(name):
            out[name] = "tests_only"
        elif docs.get(name):
            out[name] = "documented_only"
        else:
            out[name] = "unreachable"
    return out


def analyze(root: Path) -> dict:
    modules = collect_modules(root)
    build_graph(modules, root)
    graph = {name: set(info["imports"]) for name, info in modules.items()}
    text = docs_text(root)
    # shadow_mcp is the stdio MCP entry the DSH profile launches; it is not a
    # `python -m` line in the docs, so it needs an explicit root.
    roots = {"memory_tool.cli", "memory_tool.client", "memory_tool.__main__", "memory_tool.shadow_mcp"}
    roots |= doc_entry_roots(text, modules)
    roots |= imports_from_dir(root / "scripts", modules)
    roots &= set(modules)
    tests = test_references(root, modules)
    docs = doc_references(text, modules)
    categories = classify(modules, graph, roots, tests, docs)
    rows = []
    for name, info in modules.items():
        rows.append(
            {
                "module": name,
                "path": info["path"],
                "loc": info["loc"],
                "category": categories[name],
                "importers": sorted(child for child, imports in graph.items() if name in imports),
                "test_files": tests.get(name, 0),
                "doc_mentions": docs.get(name, 0),
            }
        )
    rows.sort(key=lambda row: (-row["loc"], row["module"]))
    summary: dict[str, dict] = {}
    for row in rows:
        bucket = summary.setdefault(row["category"], {"modules": 0, "loc": 0})
        bucket["modules"] += 1
        bucket["loc"] += row["loc"]
    return {
        "root": str(root),
        "total": {"modules": len(rows), "loc": sum(row["loc"] for row in rows)},
        "roots": sorted(roots),
        "summary": summary,
        "modules": rows,
    }


def render_markdown(report: dict) -> str:
    lines = [
        "# Deletion consumer manifest",
        "",
        f"Repository: `{report['root']}`",
        "",
        "## Summary",
        "",
        "| category | modules | LOC | meaning |",
        "| --- | ---: | ---: | --- |",
    ]
    meaning = {
        "runtime": "reachable from a real entry point",
        "deprecated": "approval migration surface (never delete without evidence)",
        "tests_only": "only tests reference it — a decision, not a finding",
        "documented_only": "docs name it, no runtime path — a decision",
        "unreachable": "no runtime/test/doc path (not proof of no consumer)",
    }
    for category in ("runtime", "deprecated", "tests_only", "documented_only", "unreachable"):
        bucket = report["summary"].get(category, {"modules": 0, "loc": 0})
        lines.append(f"| {category} | {bucket['modules']} | {bucket['loc']} | {meaning[category]} |")
    total = report["total"]
    lines += ["", f"Total: **{total['modules']} modules / {total['loc']} LOC**.", "", "## Roots", ""]
    for root in report["roots"]:
        lines.append(f"- `{root}`")
    for category in ("deprecated", "tests_only", "documented_only", "unreachable"):
        rows = [row for row in report["modules"] if row["category"] == category]
        if not rows:
            continue
        lines += ["", f"## {category} ({len(rows)})", "", "| module | LOC | tests | docs |", "| --- | ---: | ---: | ---: |"]
        for row in rows:
            lines.append(f"| `{row['module']}` | {row['loc']} | {row['test_files']} | {row['doc_mentions']} |")
    lines += ["", "## Runtime (top 20 by LOC)", "", "| module | LOC |", "| --- | ---: |"]
    runtime = [row for row in report["modules"] if row["category"] == "runtime"]
    for row in runtime[:20]:
        lines.append(f"| `{row['module']}` | {row['loc']} |")
    return "\n".join(lines) + "\n"


def self_test() -> int:
    modules = {
        "pkg.a": {"path": "pkg/a.py", "loc": 1, "imports": {"pkg.b"}},
        "pkg.b": {"path": "pkg/b.py", "loc": 1, "imports": set()},
        "pkg.c": {"path": "pkg/c.py", "loc": 1, "imports": set()},
        "pkg.d": {"path": "pkg/d.py", "loc": 1, "imports": set()},
    }
    graph = {name: set(info["imports"]) for name, info in modules.items()}
    categories = classify(modules, graph, {"pkg.a"}, {"pkg.d": 2}, {"pkg.c": 1})
    checks = [
        (
            "real path name",
            module_name(REPO_ROOT / "memory_tool" / "ledger" / "store.py", REPO_ROOT)
            == "memory_tool.ledger.store",
        ),
        ("reachable edge", categories["pkg.b"] == "runtime"),
        ("root", categories["pkg.a"] == "runtime"),
        ("tests_only", categories["pkg.d"] == "tests_only"),
        ("documented_only", categories["pkg.c"] == "documented_only"),
        ("unknown import ignored", resolve_target("pkg.nope", modules) is None),
        ("longest prefix", resolve_target("pkg.b.sub", modules) == "pkg.b"),
    ]
    failed = [name for name, ok in checks if not ok]
    for name, ok in checks:
        print(f"  {'ok' if ok else 'FAIL'}  {name}")
    if failed:
        print(f"self-test: {len(checks) - len(failed)}/{len(checks)}", file=sys.stderr)
        return 1
    print(f"self-test: {len(checks)}/{len(checks)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    report = analyze(REPO_ROOT)
    text = json.dumps(report, ensure_ascii=False, indent=2) if args.json else render_markdown(report)
    if args.out:
        args.out.write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
