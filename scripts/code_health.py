#!/usr/bin/env python3
"""Report the complexity, dead code and absorbed cancellations a change adds.

The simplification pass that used to be done by hand (the last one landed in
1.1.0) had lapsed for five weeks and about 130 commits. This makes the same
measurements on every pull request and on a weekly schedule, so drift is
seen when it happens rather than at the next clean-up.

- Complexity: radon's cyclomatic complexity per function. Many functions on
  the media paths are far past any sane limit already (the SDES open is about
  144), so an absolute limit would fail on day one and teach everyone to
  ignore it. Instead a change is reported when it adds a function above the
  threshold, or makes one that is already above it worse.
- Dead code: vulture at a confidence floor. Findings are compared by file and
  message, without line numbers, as scripts/mypy_new_findings.py does, so code
  that only moves does not show up as new. False positives that vulture cannot
  see past (names used only in quoted annotations, callback signatures, public
  re-exports) are listed with their reason in the allowlist file.
- Absorbed cancellations: an ``except`` in an ``async def`` that catches
  ``asyncio.CancelledError`` (by name, as ``BaseException``, or bare) and does
  not raise again. That is right where a task waits for something it has just
  cancelled itself, and wrong when the cancellation was meant for the task
  doing the waiting: a stop then waits out whatever the task does next. The
  two cannot be told apart by reading the handler, and there are deliberate
  ones already, so a change is reported when it adds one to a function; the
  question for the author is whether the caller's cancel still ends the task.

Report only: the exit status is 0 whatever is found, unless --strict.

Usage:
  code_health.py --base REF [options]   findings HEAD adds against REF
  code_health.py --full [options]       every finding above the floors
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

_VULTURE = re.compile(
    r"^(?P<file>[^:]+\.py):(?P<line>\d+): (?P<msg>.*) \((?P<conf>\d+)% confidence"
)


@dataclass(frozen=True)
class Func:
    file: str
    name: str
    line: int
    complexity: int


@dataclass(frozen=True)
class Dead:
    file: str
    line: int
    msg: str


@dataclass(frozen=True)
class Absorbed:
    file: str
    name: str
    line: int
    caught: str


def _git(*args: str, cwd: str | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


def _fork_point(base: str) -> str | None:
    """Where HEAD left ``base``, or None when the two share no history.

    A branch pushed as a fresh root commit has nothing in common with what it
    replaced, and a base that was never fetched cannot be resolved at all.
    """
    try:
        return _git("merge-base", base, "HEAD").strip() or None
    except subprocess.CalledProcessError:
        return None


def _excluded(path: str, excludes: list[str]) -> bool:
    return any(path == e or path.startswith(e.rstrip("/") + "/") for e in excludes)


def _py_files(root: str, paths: list[str], excludes: list[str]) -> list[str]:
    out = []
    for p in paths:
        base = Path(root, p)
        files = [base] if base.is_file() else sorted(base.rglob("*.py"))
        for f in files:
            rel = f.relative_to(root).as_posix()
            if not _excluded(rel, excludes):
                out.append(rel)
    return out


def functions(root: str, files: list[str]) -> dict[str, Func]:
    """Every function and method in ``files``, keyed by file and dotted name."""
    from radon.complexity import cc_visit  # tools-only dependency, imported late

    out: dict[str, Func] = {}
    for rel in files:
        path = Path(root, rel)
        if not path.is_file():
            continue
        try:
            blocks = cc_visit(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for b in blocks:
            if b.__class__.__name__ == "Class":
                continue
            name = (
                f"{b.classname}.{b.name}" if getattr(b, "classname", None) else b.name
            )
            out[f"{rel}::{name}"] = Func(rel, name, b.lineno, b.complexity)
    return out


def dead_code(
    root: str, paths: list[str], excludes: list[str], allowlist: str | None, floor: int
) -> list[Dead]:
    """vulture's findings at or above ``floor`` percent confidence.

    A path missing from ``root`` (a package the change adds) is skipped. Any
    other failure to run is raised: read as "no findings", a broken baseline
    run would report every finding in the head as new.
    """
    present = [p for p in paths if Path(root, p).exists()]
    if not present:
        return []
    cmd = [sys.executable, "-m", "vulture", *present]
    if allowlist:
        cmd.append(os.path.abspath(allowlist))
    cmd += ["--min-confidence", str(floor)]
    if excludes:
        cmd += ["--exclude", ",".join(excludes)]
    res = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
    if res.returncode not in (0, 3):  # 3: dead code found
        raise RuntimeError(
            f"vulture failed in {root} (exit {res.returncode}): {res.stderr.strip()}"
        )
    out = []
    for raw in res.stdout.splitlines():
        m = _VULTURE.match(raw.strip())
        if m:
            out.append(Dead(m["file"], int(m["line"]), m["msg"]))
    return out


def new_dead(base: list[Dead], head: list[Dead]) -> list[Dead]:
    seen = Counter((d.file, d.msg) for d in base)
    added = []
    for d in head:
        if seen[(d.file, d.msg)]:
            seen[(d.file, d.msg)] -= 1
        else:
            added.append(d)
    return added


_CANCELLING = {"CancelledError", "BaseException"}
_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)


def _caught(node: ast.expr | None) -> set[str]:
    """The exception names an ``except`` clause lists; empty for a bare one."""
    if isinstance(node, ast.Tuple):
        return set().union(*(_caught(e) for e in node.elts))
    if isinstance(node, ast.Attribute):
        return {node.attr}
    if isinstance(node, ast.Name):
        return {node.id}
    return set()


def _raises(body: list[ast.stmt]) -> bool:
    """Whether ``body`` holds a ``raise`` of its own (not a nested function's)."""
    stack: list[ast.AST] = list(body)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.Raise):
            return True
        if not isinstance(node, _SCOPES):
            stack.extend(ast.iter_child_nodes(node))
    return False


def absorbed_in(source: str, file: str = "<source>") -> list[Absorbed]:
    """The handlers in ``source`` that catch a cancellation in a coroutine
    and do not raise again."""
    out: list[Absorbed] = []

    def walk(node: ast.AST, qual: tuple[str, ...], in_async: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, _SCOPES):
                name = getattr(child, "name", "<lambda>")
                walk(child, (*qual, name), isinstance(child, ast.AsyncFunctionDef))
                continue
            if in_async and isinstance(child, ast.ExceptHandler):
                caught = _caught(child.type)
                bare = child.type is None
                if (bare or caught & _CANCELLING) and not _raises(child.body):
                    out.append(
                        Absorbed(
                            file,
                            ".".join(qual),
                            child.lineno,
                            "bare except" if bare else ", ".join(sorted(caught)),
                        )
                    )
            walk(child, qual, in_async)

    walk(ast.parse(source), (), False)
    return out


def absorbed_cancellations(root: str, files: list[str]) -> list[Absorbed]:
    out: list[Absorbed] = []
    for rel in files:
        path = Path(root, rel)
        if not path.is_file():
            continue
        try:
            out += absorbed_in(path.read_text(encoding="utf-8"), rel)
        except SyntaxError:
            continue
    return out


def new_absorbed(base: list[Absorbed], head: list[Absorbed]) -> list[Absorbed]:
    """Head's handlers beyond the number their function had in base. Counted
    by function, not by line, so a handler that only moves is not new; the
    ones reported are a function's last, which is where additions tend to be."""
    seen = Counter((a.file, a.name) for a in base)
    added = []
    for a in head:
        if seen[(a.file, a.name)]:
            seen[(a.file, a.name)] -= 1
        else:
            added.append(a)
    return added


def worse_functions(
    base: dict[str, Func], head: dict[str, Func], threshold: int
) -> list[tuple[Func, int | None]]:
    """Head functions above ``threshold`` that are new or more complex than in base."""
    out = []
    for key, f in head.items():
        if f.complexity <= threshold:
            continue
        before = base.get(key)
        if before is None or f.complexity > before.complexity:
            out.append((f, before.complexity if before else None))
    return sorted(out, key=lambda t: -t[0].complexity)


def _annotate(file: str, line: int, title: str, msg: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning file={file},line={line},title={title}::{msg}")


def _emit(lines: list[str]) -> None:
    text = "\n".join(lines) + "\n"
    sys.stdout.write(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text)


def run_diff(args: argparse.Namespace) -> int:
    # Where HEAD left the base branch, so changes made on the base since then
    # are not counted against this one.
    base = _fork_point(args.base)
    if base is None:
        _emit(
            [
                f"`{args.base}` shares no history with this commit (the branch "
                "was rewritten, or the base was not fetched), so there is "
                "nothing to compare against. The whole tree is reported instead.",
                "",
            ]
        )
        return run_full(args)

    from radon.complexity import cc_rank

    changed = [
        p
        for p in _git("diff", "--name-only", "--diff-filter=AMR", base, "HEAD").split()
        if p.endswith(".py")
        and any(p == q or p.startswith(q.rstrip("/") + "/") for q in args.paths)
        and not _excluded(p, args.exclude)
    ]
    with tempfile.TemporaryDirectory() as tmp:
        base_root = os.path.join(tmp, "base")
        _git("worktree", "add", "--detach", "-q", base_root, base)
        try:
            worse = worse_functions(
                functions(base_root, changed), functions(".", changed), args.threshold
            )
            added = new_dead(
                dead_code(
                    base_root, args.paths, args.exclude, args.allowlist, args.floor
                ),
                dead_code(".", args.paths, args.exclude, args.allowlist, args.floor),
            )
            absorbed = new_absorbed(
                absorbed_cancellations(base_root, changed),
                absorbed_cancellations(".", changed),
            )
        finally:
            _git("worktree", "remove", "--force", base_root)

    out = [
        f"### Code health: {len(worse)} function(s) over complexity {args.threshold} "
        f"made worse, {len(added)} new dead-code finding(s), {len(absorbed)} new "
        "absorbed cancellation(s)",
        "",
        f"Against `{args.base}`. Report only; see `scripts/code_health.py`.",
    ]
    if worse:
        out += ["", "| Function | Complexity | Before |", "|---|---|---|"]
        for f, before in worse:
            was = "new" if before is None else str(before)
            out.append(
                f"| `{f.file}:{f.line}` `{f.name}` | {f.complexity} "
                f"({cc_rank(f.complexity)}) | {was} |"
            )
            _annotate(
                f.file,
                f.line,
                "complexity",
                f"{f.name}: complexity {f.complexity} ({cc_rank(f.complexity)}), "
                f"{'new' if before is None else f'was {before}'}",
            )
    if added:
        out += ["", "```"]
        for d in added:
            out.append(f"{d.file}:{d.line}: {d.msg}")
            _annotate(d.file, d.line, "dead code", d.msg)
        out.append("```")
    if absorbed:
        out += [
            "",
            "New handlers that catch a cancellation in a coroutine and do not "
            "raise again. Right when the task waits for something it cancelled "
            "itself; check that a cancel of this task still ends it:",
            "",
            "```",
        ]
        for a in absorbed:
            out.append(f"{a.file}:{a.line}: {a.name}: except {a.caught}")
            _annotate(
                a.file,
                a.line,
                "absorbed cancellation",
                f"{a.name}: except {a.caught} without a raise absorbs a "
                "cancellation of this task; does a caller's cancel still end it?",
            )
        out.append("```")
    _emit(out)
    return 1 if args.strict and (worse or added or absorbed) else 0


def run_full(args: argparse.Namespace) -> int:
    from radon.complexity import cc_rank

    files = _py_files(".", args.paths, args.exclude)
    funcs = sorted(
        (f for f in functions(".", files).values() if f.complexity > args.threshold),
        key=lambda f: -f.complexity,
    )
    grades = Counter(cc_rank(f.complexity) for f in functions(".", files).values())
    dead = dead_code(".", args.paths, args.exclude, args.allowlist, args.floor)
    absorbed = Counter(a.file for a in absorbed_cancellations(".", files))
    out = [
        "### Code health: full report",
        "",
        "Functions by complexity grade: "
        + ", ".join(f"{g} {grades[g]}" for g in "ABCDEF"),
        "",
        f"#### {len(funcs)} function(s) over complexity {args.threshold}",
        "",
        "| Function | Complexity |",
        "|---|---|",
    ]
    out += [
        f"| `{f.file}:{f.line}` `{f.name}` | {f.complexity} ({cc_rank(f.complexity)}) |"
        for f in funcs[: args.top]
    ]
    if len(funcs) > args.top:
        out.append(f"| ... and {len(funcs) - args.top} more | |")
    out += ["", f"#### {len(dead)} dead-code finding(s) at {args.floor}%+", ""]
    if dead:
        out += ["```", *(f"{d.file}:{d.line}: {d.msg}" for d in dead), "```"]
    out += [
        "",
        f"#### {sum(absorbed.values())} handler(s) that absorb a cancellation "
        "in a coroutine",
        "",
        *(f"- `{file}`: {n}" for file, n in sorted(absorbed.items())),
    ]
    _emit(out)
    return 1 if args.strict and (funcs or dead) else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--base", help="git ref to compare HEAD against")
    mode.add_argument("--full", action="store_true", help="report every finding")
    ap.add_argument("--paths", nargs="+", required=True, help="package dirs to scan")
    ap.add_argument("--exclude", nargs="*", default=[], help="paths to skip")
    ap.add_argument("--allowlist", help="vulture allowlist (whitelist) file")
    ap.add_argument("--threshold", type=int, default=20, help="complexity limit (C=20)")
    ap.add_argument("--floor", type=int, default=80, help="vulture min confidence")
    ap.add_argument("--top", type=int, default=30, help="rows in the full report")
    ap.add_argument("--strict", action="store_true", help="exit 1 on any finding")
    args = ap.parse_args(argv)
    return run_full(args) if args.full else run_diff(args)


if __name__ == "__main__":
    sys.exit(main())
