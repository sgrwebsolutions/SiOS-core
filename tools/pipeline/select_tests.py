#!/usr/bin/env python3
"""Select the test modules related to the files changed since a git base.

Used by scripts/test_fast.sh while building an upgrade. The full suite
(scripts/test.sh) stays the gate at the end of every upgrade.

Mapping rules (a changed file selects a test module when any rule matches):
  * the test module itself changed;
  * a Python source file src/sios/a/b.py changed and the test mentions
    "sios.a.b" or the path "src/sios/a/b.py";
  * a non-Python asset (web UI, scripts, installer, tools, docs) changed and
    the test mentions its repo path or its file name;
  * a shared file changed (tests/helpers.py, pyproject.toml, scripts/test.sh,
    src/sios/__init__.py, the protected manifest): everything is selected.
A fixed smoke set always runs.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"

SMOKE = [
    "test_protected",
    "test_chat_router",
    "test_boot_safety_sentinel",
    "test_security_audit",
    "test_human_conversation_u78",
]

RUN_ALL_FILES = {
    "tests/helpers.py",
    "tests/__init__.py",
    "pyproject.toml",
    "scripts/test.sh",
    "src/sios/__init__.py",
    "src/sios/__main__.py",
    "tools/pipeline/run_modules.py",
}
RUN_ALL_PREFIXES: tuple[str, ...] = ("tests/helpers",)


def git_lines(*args: str) -> list[str]:
    out = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def changed_files(base: str) -> list[str]:
    files = set(git_lines("diff", "--name-only", base, "--"))
    files.update(git_lines("ls-files", "--others", "--exclude-standard"))
    return sorted(files)


def module_for_source(path: str) -> str | None:
    if not (path.startswith("src/sios/") and path.endswith(".py")):
        return None
    mod = path[len("src/"):-3].replace("/", ".")
    if mod.endswith(".__init__"):
        mod = mod[: -len(".__init__")]
    return mod


def mentions(text: str, needle: str) -> bool:
    return needle in text


def select(base: str) -> dict[str, object]:
    changed = changed_files(base)
    modules = sorted(p.stem for p in TESTS.glob("test_*.py"))
    texts = {m: (TESTS / f"{m}.py").read_text(encoding="utf-8", errors="replace") for m in modules}
    selected: dict[str, set[str]] = {m: set() for m in SMOKE if m in texts}
    for m in selected:
        selected[m].add("smoke")
    run_all_reason = ""
    unmapped: list[str] = []
    for path in changed:
        if path in RUN_ALL_FILES or path.startswith(RUN_ALL_PREFIXES):
            run_all_reason = path
            continue
        hits: list[str] = []
        if path.startswith("tests/") and Path(path).stem in texts and Path(path).parent == Path("tests"):
            hits.append(Path(path).stem)
        mod = module_for_source(path)
        if mod:
            for m, text in texts.items():
                if mentions(text, mod) or mentions(text, path):
                    hits.append(m)
        elif not path.startswith("tests/test_"):
            name = Path(path).name
            for m, text in texts.items():
                if mentions(text, path) or (len(name) > 6 and mentions(text, name)):
                    hits.append(m)
        if not hits:
            unmapped.append(path)
        for m in hits:
            selected.setdefault(m, set()).add(path)
    if run_all_reason:
        for m in modules:
            selected.setdefault(m, set()).add("shared:" + run_all_reason)
    return {
        "base": base,
        "changed": changed,
        "run_all": bool(run_all_reason),
        "run_all_reason": run_all_reason,
        "unmapped": unmapped,
        "selected": {m: sorted(v) for m, v in sorted(selected.items())},
        "total_modules": len(modules),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base", default="HEAD", help="git ref to diff against (default HEAD)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--list", action="store_true", help="print selected module names, one per line")
    args = ap.parse_args()
    result = select(args.base)
    if args.list:
        print("\n".join(result["selected"]))  # type: ignore[arg-type]
    elif args.json:
        print(json.dumps(result, indent=2))
    else:
        sel = result["selected"]
        print(f"base: {result['base']}")
        print(f"changed files: {len(result['changed'])}")  # type: ignore[arg-type]
        for path in result["changed"]:  # type: ignore[union-attr]
            print(f"  {path}")
        if result["run_all"]:
            print(f"shared file changed ({result['run_all_reason']}): running every module")
        print(f"selected modules: {len(sel)} of {result['total_modules']}")  # type: ignore[arg-type]
        for m, why in sel.items():  # type: ignore[union-attr]
            print(f"  {m}  <- {', '.join(why)}")
        if result["unmapped"]:
            print("changed files with no direct test match (covered by smoke set + full suite):")
            for path in result["unmapped"]:  # type: ignore[union-attr]
                print(f"  {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
