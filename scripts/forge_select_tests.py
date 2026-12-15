"""Choose which tests a task's test round runs (CF-287).

A task round runs only the tests its change can affect. The release branch, the
default branch and a group branch always run every suite in full; this module is
only asked about a task branch, diffed against the branch its PR targets.

For each suite in `.agentforge/app.yaml` `tests:` the answer is one of:

- ``skipped``: no changed file is the suite's business. Its pod does not start.
- ``selected``: the suite runs only the chosen test paths, handed to its command
  in ``FORGE_SELECTED_TESTS`` (whitespace-separated, relative to the suite's
  ``workdir``, or to the repository root when it has none).
- ``full``: the suite runs as it always has. Anything this module is not sure
  about ends here: an unknown never skips tests.

A suite's optional ``select`` block says what its modules are::

    select:
      modules:
        workflows:
          paths: [portal/workflows/**]
          tests: [portal/tests/test_workflow*.py]
      always_full: [portal/core/**]       # also BUILTIN_ALWAYS_FULL
      ignore: [notes/**]                  # also BUILTIN_IGNORE
      tests: [portal/tests/**/test_*.py]  # every test file of the suite
      graph: auto                         # how changes spread: auto, python or none
      native: [npx, vitest, related, --run, "{files}"]  # optional: let the runner choose

How a file is judged, for one suite, in this order:

1. It matches ``always_full`` (the suite's, or the built-in list): full.
2. One of the suite's modules claims it (its ``paths`` or ``tests``): that module is chosen.
3. It matches ``ignore`` (the suite's, or the built-in list): it is nobody's business.
4. Another suite claims it: not this suite's business, unless code in this suite imports it.
5. Otherwise it is unmapped: full.

Then the suite's dependency graph spreads the change: every module of the suite
whose code depends on a changed file is chosen too, and so is every test file of
the suite that depends on one. The core above knows no language; a graph is one
function in ``GRAPHS``:

- ``python``: a static ``ast`` import scan of the whole repo (direct and indirect imports).
- ``none``: paths only. A module is its globs and nothing spreads.
- ``auto`` (the default): ``python``, which does nothing in a repo with no Python.
- ``js``, ``ts``, ``go``, ``rust``, ``gradle``, ``maven``, ``dotnet`` are reserved
  (``PLANNED_GRAPHS``). Until one is written, a suite that names it runs in full
  unless it has ``native``. Adding one: a function ``(files, read) -> {file: the
  files that depend on it}``, registered in ``GRAPHS``.

A chosen module that lists no ``tests`` runs the suite in full, unless the suite
has ``native``: a command the test runner already has for "only what this change
affects" (``npx vitest related {files} --run``, ``npx jest --findRelatedTests
{files}``, ``go test {modules}``, ``./gradlew {modules}``). The pod then runs that
instead of ``command``, with ``{files}`` (the changed files the suite cares about),
``{modules}`` (the chosen module names) and ``{tests}`` (the chosen test paths)
substituted, all relative to the suite's ``workdir``. An argument that is exactly a
placeholder becomes one argument per item. The pod also gets
``FORGE_SELECTED_FILES`` and ``FORGE_SELECTED_MODULES``.

A suite with no ``select`` is inferred: it claims everything under its
``workdir`` (the whole repository when it has none), apart from a deeper suite's
``workdir``. Its command was never told about ``FORGE_SELECTED_TESTS``, so it
runs in full or is skipped, never narrowed. ``infer_modules`` proposes a
``select`` block for it (Django apps, top-level Python packages with tests,
top-level frontend directories), which is what the CLI prints with ``--propose``.

This file depends on nothing but the standard library and PyYAML, so a repository
can vendor it for its own CI::

    python -m forge_runtime.select_tests --suite portal --base origin/main

prints ``ALL``, ``NONE`` or the test paths on stdout, and the reason on stderr.
"""

from __future__ import annotations

import argparse
import ast
import functools
import json
import posixpath
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ENV = "FORGE_SELECTED_TESTS"
FILES_ENV = "FORGE_SELECTED_FILES"
MODULES_ENV = "FORGE_SELECTED_MODULES"
PLACEHOLDERS = ("{files}", "{modules}", "{tests}")

FULL, SELECTED, SKIPPED = "full", "selected", "skipped"

# Files whose change can affect any test: settings, dependencies and their locks, test
# configuration, migrations, the contract and CI.
BUILTIN_ALWAYS_FULL: tuple[str, ...] = (
    ".agentforge/**",
    ".github/**",
    "conftest.py",
    "**/migrations/**",
    "settings.py",
    "**/settings/**",
    "requirements*.txt",
    "**/requirements/**",
    "*.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "package.json",
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "pytest.ini",
    "tox.ini",
    "Makefile",
    "tsconfig*.json",
    "vitest.config.*",
    "jest.config.*",
)

# Files no test reads, unless a module claims them.
BUILTIN_IGNORE: tuple[str, ...] = ("*.md", "docs/**", "LICENSE", "LICENSE.*", ".gitignore", ".dockerignore")

# Where a Python import root starts: the repository root, and any directory with one of these.
ROOT_MARKERS = ("pyproject.toml", "setup.py", "setup.cfg", "manage.py")

# The most files a diff may list before the selection gives up and runs everything.
MAX_CHANGED = 3000


# ---------------------------------------------------------------------------
# Globs
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=4096)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    """A glob as a regex over a repo-relative POSIX path.

    ``*`` stays in one directory, ``**`` crosses them, ``?`` is one character. A
    pattern with no ``/`` matches a file's name at any depth (as in .gitignore); one
    ending in ``/`` means everything under that directory.
    """
    pattern = pattern.strip()
    if pattern.endswith("/"):
        pattern += "**"
    if pattern.startswith("/"):
        pattern = pattern[1:]
    elif "/" not in pattern:
        pattern = "**/" + pattern
    out, i = [], 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("/**", i) and i + 3 == len(pattern):
            out.append("(?:/.*)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches(path: str, patterns: Iterable[str]) -> str:
    """The first pattern that matches ``path``, or ""."""
    for pattern in patterns:
        if pattern and _glob_regex(pattern).match(path):
            return pattern
    return ""


def _under(path: str, root: str) -> bool:
    return not root or path == root or path.startswith(root.rstrip("/") + "/")


# ---------------------------------------------------------------------------
# The repository: its files and a lazily built import graph
# ---------------------------------------------------------------------------


class Repo:
    """The files at the commit being tested, and their Python import graph.

    ``read`` returns a file's text, or None. Only Python files are ever read, and
    only once a suite needs the graph.
    """

    def __init__(self, files: Iterable[str], read: Callable[[str], str | None]) -> None:
        self.files = sorted(set(files))
        self._read = read
        self._graphs: dict[str, dict[str, set[str]]] = {}

    def importers(self, paths: Iterable[str], graph_name: str = "python", *, direct: bool = False) -> set[str]:
        """Every file that depends on any of ``paths``, directly or through others (not ``paths`` themselves).

        ``direct`` stops at the files that import ``paths`` themselves.
        """
        start = set(paths)
        kinds = GRAPH_FILES.get(graph_name)
        if kinds is not None and not any(path.endswith(kinds) for path in start):
            return set()  # nothing this graph knows about: don't build it
        graph = self._graph(graph_name)
        if direct:
            return {parent for path in start for parent in graph.get(path, ())} - start
        seen: set[str] = set()
        todo = list(start)
        while todo:
            for parent in graph.get(todo.pop(), ()):
                if parent not in seen:
                    seen.add(parent)
                    todo.append(parent)
        return seen - start

    def _graph(self, name: str) -> dict[str, set[str]]:
        if name not in self._graphs:
            build = GRAPHS[name]
            self._graphs[name] = build(self.files, self._read) if build is not None else {}
        return self._graphs[name]


def _python_roots(files: list[str]) -> list[str]:
    roots = {""}
    for path in files:
        directory, _, name = path.rpartition("/")
        if name in ROOT_MARKERS:
            roots.add(directory)
            roots.add(f"{directory}/src" if directory else "src")
    return sorted(roots, key=len, reverse=True)


def _module_name(path: str, roots: list[str]) -> str:
    root = next(r for r in roots if _under(path, r))
    rel = path[len(root) + 1 :] if root else path
    rel = rel[: -len(".py")]
    if rel.endswith("/__init__"):
        rel = rel[: -len("/__init__")]
    elif rel == "__init__":
        return ""
    return rel.replace("/", ".")


def _imported_names(tree: ast.AST, module: str, is_package: bool) -> set[str]:
    names: set[str] = set()

    def prefixes(dotted: str) -> list[str]:
        parts = dotted.split(".")
        return [".".join(parts[: i + 1]) for i in range(len(parts))]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.update(prefixes(alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                package = module if is_package else module.rpartition(".")[0]
                for _ in range(node.level - 1):
                    package = package.rpartition(".")[0]
                base = ".".join(p for p in (package, node.module or "") if p)
            else:
                base = node.module or ""
            if base:
                names.update(prefixes(base))
            for alias in node.names:
                if alias.name != "*":
                    names.add(f"{base}.{alias.name}" if base else alias.name)
    return names


def python_importers(files: list[str], read: Callable[[str], str | None]) -> dict[str, set[str]]:
    """``{file: the files that import it}`` for every Python file, from a static scan.

    Imports anywhere in a file count, including inside functions. Module names come
    from the nearest import root (``ROOT_MARKERS``); a name two roots both define
    links to both, which can only add tests.
    """
    py = [f for f in files if f.endswith(".py")]
    roots = _python_roots(files)
    by_name: dict[str, set[str]] = {}
    names: dict[str, str] = {}
    for path in py:
        name = _module_name(path, roots)
        names[path] = name
        if name:
            by_name.setdefault(name, set()).add(path)
    importers: dict[str, set[str]] = {}
    for path in py:
        text = read(path)
        if text is None:
            continue
        try:
            tree = ast.parse(text, filename=path)
        except (SyntaxError, ValueError):
            continue
        for name in _imported_names(tree, names[path], path.endswith("__init__.py")):
            for target in by_name.get(name, ()):
                if target != path:
                    importers.setdefault(target, set()).add(path)
    return importers


# The dependency graphs: name -> (files, read) -> {file: the files that depend on it}.
# None is the path-only graph. A new ecosystem is one function here, and its name
# moved out of PLANNED_GRAPHS.
GRAPHS: dict[str, Callable[[list[str], Callable[[str], str | None]], dict[str, set[str]]] | None] = {
    "python": python_importers,
    "none": None,
}
# The files each graph is built from; a change to anything else cannot spread through it.
GRAPH_FILES: dict[str, tuple[str, ...]] = {"python": (".py",)}
PLANNED_GRAPHS = ("js", "ts", "go", "rust", "gradle", "maven", "dotnet")
GRAPH_NAMES = ("auto", *GRAPHS, *PLANNED_GRAPHS)


def graph_for(select: dict[str, Any] | None) -> str:
    """The graph a suite's changes spread through: a name in ``GRAPHS``, or a planned one."""
    name = str((select or {}).get("graph") or "auto")
    return "python" if name == "auto" else name


# ---------------------------------------------------------------------------
# Choosing
# ---------------------------------------------------------------------------


@dataclass
class Choice:
    mode: str
    reason: str
    modules: list[str] = field(default_factory=list)
    tests: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    # The `native` command with its placeholders filled, or [] to run the suite's own command.
    command: list[str] = field(default_factory=list)
    inferred: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "reason": self.reason, "modules": self.modules, "tests": self.tests,
                "files": self.files, "command": self.command, "inferred": self.inferred}


@dataclass
class _Suite:
    name: str
    workdir: str
    select: dict[str, Any] | None

    @property
    def modules(self) -> dict[str, dict[str, list[str]]]:
        return (self.select or {}).get("modules") or {}

    def module_globs(self, module: str) -> list[str]:
        spec = self.modules[module]
        return list(spec.get("paths") or []) + list(spec.get("tests") or [])

    def claimed_by(self, path: str) -> list[str]:
        return [m for m in self.modules if matches(path, self.module_globs(m))]

    def code_of(self, path: str) -> list[str]:
        """The modules whose ``paths`` (not ``tests``) hold ``path``."""
        return [m for m in self.modules if matches(path, self.modules[m].get("paths") or [])]

    @property
    def test_scope(self) -> list[str]:
        scope = list((self.select or {}).get("tests") or [])
        for spec in self.modules.values():
            scope += list(spec.get("tests") or [])
        return scope


def _suites(tests: dict[str, Any]) -> list[_Suite]:
    out = []
    for name, suite in tests.items():
        suite = suite or {}
        workdir = str(suite.get("workdir") or "").strip("/")
        out.append(_Suite(name, "" if workdir == "." else workdir, suite.get("select")))
    return out


def _owns_inferred(suite: _Suite, path: str, others: list[_Suite]) -> bool:
    """An inferred suite owns what is under its workdir and not under a deeper suite's workdir."""
    if not _under(path, suite.workdir):
        return False
    return not any(
        o.workdir and len(o.workdir) > len(suite.workdir) and _under(o.workdir, suite.workdir) and _under(path, o.workdir)
        for o in others if o.select is None
    )


def _claimed_elsewhere(suite: _Suite, path: str, suites: list[_Suite]) -> bool:
    for other in suites:
        if other is suite:
            continue
        if other.select is not None:
            if other.claimed_by(path):
                return True
        elif other.workdir and _owns_inferred(other, path, suites):
            return True
    return False


def _relative(path: str, workdir: str) -> str:
    return posixpath.relpath(path, workdir) if workdir else path


def native_command(template: list[str], values: dict[str, list[str]]) -> list[str]:
    """``template`` with ``{files}``, ``{modules}`` and ``{tests}`` filled from ``values``.

    An argument that is exactly a placeholder becomes one argument per item; one that
    contains a placeholder gets the items joined by spaces.
    """
    out: list[str] = []
    for arg in template:
        if arg in PLACEHOLDERS:
            out.extend(values[arg[1:-1]])
            continue
        for placeholder in PLACEHOLDERS:
            if placeholder in arg:
                arg = arg.replace(placeholder, " ".join(values[placeholder[1:-1]]))
        out.append(arg)
    return out


def _module_tests(suite: _Suite, module: str) -> list[str]:
    return list(suite.modules[module].get("tests") or [])


def _choose(suite: _Suite, changed: list[str], repo: Repo, suites: list[_Suite],
            gone: set[str] = frozenset()) -> Choice:
    select = suite.select or {}
    always = list(BUILTIN_ALWAYS_FULL) + list(select.get("always_full") or [])
    ignore = list(BUILTIN_IGNORE) + list(select.get("ignore") or [])
    inferred = suite.select is None
    native = list(select.get("native") or [])
    graph = graph_for(select)
    hits: dict[str, str] = {}  # module -> why
    own: list[str] = []  # the changed files this suite's modules claim
    foreign: list[str] = []  # the changed files another suite claims
    for path in changed:
        if pattern := matches(path, always):
            return Choice(FULL, f"{path} matches always_full `{pattern}`", inferred=inferred)
        if inferred:
            if _owns_inferred(suite, path, suites):
                if matches(path, ignore):
                    continue
                where = f"under {suite.workdir}/" if suite.workdir else "in the repository"
                return Choice(FULL, f"{path} is {where} and this suite has no `select` to narrow it",
                              inferred=True)
        else:
            owners = suite.claimed_by(path)
            if owners:
                own.append(path)
                for module in owners:
                    hits.setdefault(module, f"{path} changed")
                continue
            if matches(path, suite.test_scope):
                own.append(path)  # a test file of the suite that no module names: it runs itself
                continue
        if matches(path, ignore):
            continue
        if _claimed_elsewhere(suite, path, suites):
            foreign.append(path)
            continue
        return Choice(FULL, f"{path} maps to no module", inferred=inferred)

    if graph not in GRAPHS:
        # A planned graph: nothing can say what depends on what, so only `native` may narrow.
        if inferred or not native:
            return Choice(FULL, f"the `{graph}` dependency graph is not available yet, so a change can't be "
                                "traced through it", modules=sorted(hits), inferred=inferred)
        graph = "none"

    relevant = [p for p in changed if not matches(p, ignore)]
    traced = GRAPH_FILES.get(graph)
    for path in sorted(set(own) & gone):
        if traced and path.endswith(traced) and not matches(path, suite.test_scope):
            # The graph is read from what is there: what imported the deleted file can't be traced.
            return Choice(FULL, f"{path} was deleted, so what imported it can't be traced", modules=sorted(hits))
    if inferred:
        for path in relevant:
            dependents = [f for f in sorted(repo.importers([path], graph)) if _owns_inferred(suite, f, suites)]
            if dependents:
                return Choice(FULL, f"{dependents[0]} depends on {path}", inferred=True)
        return Choice(SKIPPED, _skip_reason(foreign), inferred=True)

    scope = suite.test_scope
    changed_modules = set(hits)  # chosen because their own files changed
    affected_tests: set[str] = set()
    triggers: set[str] = set()  # another suite's changed files this suite's code depends on
    for path in relevant:
        # One step: the modules and test files that import the change themselves. Following
        # imports all the way reaches nearly every test of a Django project through its models.
        for dependent in sorted(repo.importers([path], graph, direct=True)):
            for module in suite.code_of(dependent):
                hits.setdefault(module, f"imports {path}")
                triggers.add(path)
            if scope and matches(dependent, scope):
                affected_tests.add(dependent)
                triggers.add(path)
        if scope and matches(path, scope) and path not in gone:
            affected_tests.add(path)

    if not hits and not affected_tests:
        return Choice(SKIPPED, _skip_reason(foreign))
    modules = sorted(hits)
    globs = [g for m in modules for g in _module_tests(suite, m)]
    module_tests = {f for f in repo.files if matches(f, globs)} if globs else set()
    tests = sorted(affected_tests | module_tests)
    why = "; ".join(f"{m}: {hits[m]}" for m in modules)
    if affected_tests - module_tests:
        why = f"{why}; and test files that depend on the change" if why else "test files that depend on the change"
    rel_tests = [_relative(t, suite.workdir) for t in tests]
    files = [_relative(f, suite.workdir) for f in sorted((set(own) | triggers) - gone)]

    if native:
        joined = " ".join(native)
        if "{tests}" in joined and not tests:
            return Choice(FULL, f"`native` needs {{tests}} and no test file matches {', '.join(modules)}",
                          modules=modules)
        if "{files}" in joined and not files:
            return Choice(FULL, "`native` needs {files} and none of the changed files is this suite's",
                          modules=modules)
        command = native_command(native, {"files": files, "modules": modules, "tests": rel_tests})
        return Choice(SELECTED, why, modules=modules, tests=rel_tests, files=files, command=command)

    # A module that lists no tests runs the suite in full when its own files change. One that
    # only imports the change adds nothing: the test files that reach the change are already in.
    for module in sorted(changed_modules):
        if not _module_tests(suite, module):
            return Choice(FULL, f"module {module} lists no tests ({hits[module]})", modules=modules)
    if not tests:
        return Choice(FULL, f"no test file matches the tests of {', '.join(modules)}", modules=modules)
    return Choice(SELECTED, why, modules=modules, tests=rel_tests, files=files)


def _skip_reason(foreign: list[str]) -> str:
    if not foreign:
        return "only files no suite tests changed"
    return "no changed file is in its modules or imported by them"


def select(tests: dict[str, Any], changed: Iterable[str], repo: Repo, *, base: str = "",
           removed: Iterable[str] = ()) -> dict[str, Any]:
    """The choice for every suite: ``{"base", "changed", "suites": {name: Choice.as_dict()}}``.

    ``tests`` is the contract's ``tests:`` as plain data (each suite's ``workdir``
    and ``select``). ``changed`` is every path the diff touches, a rename's old and
    new path both; ``removed`` the ones no longer there. A removed file is never handed
    to a command (a path that doesn't exist must fail a suite, not pass it), and a
    removed file a graph would have traced runs its suite in full.
    """
    changed = sorted({str(p).strip("/") for p in changed if str(p).strip()})
    gone = {str(p).strip("/") for p in removed}
    suites = _suites(tests)
    if len(changed) > MAX_CHANGED:
        reason = f"{len(changed)} files changed, more than the {MAX_CHANGED} a selection reads"
        chosen = {s.name: Choice(FULL, reason, inferred=s.select is None).as_dict() for s in suites}
    else:
        chosen = {s.name: _choose(s, changed, repo, suites, gone).as_dict() for s in suites}
    return {"base": base, "changed": changed, "suites": chosen}


def everything_full(tests: dict[str, Any], reason: str, *, base: str = "", changed: Iterable[str] = ()) -> dict:
    """A selection that runs every suite in full, saying why."""
    return {"base": base, "changed": sorted(set(changed)),
            "suites": {name: Choice(FULL, reason, inferred=not (s or {}).get("select")).as_dict()
                       for name, s in tests.items()}}


def suite_inputs(contract_tests: dict[str, Any]) -> dict[str, Any]:
    """The part of a parsed contract's ``tests:`` this module reads, from models or dicts."""
    out = {}
    for name, suite in contract_tests.items():
        if hasattr(suite, "model_dump"):
            raw = suite.model_dump(exclude_none=True)
            sel = getattr(suite, "select", None)
            out[name] = {"workdir": raw.get("workdir") or "",
                         "select": sel.model_dump() if sel is not None else None}
        else:
            raw_select = (suite or {}).get("select")
            if isinstance(raw_select, dict) and isinstance(raw_select.get("native"), str):
                raw_select = {**raw_select, "native": shlex.split(raw_select["native"])}
            out[name] = {"workdir": (suite or {}).get("workdir") or "", "select": raw_select}
    return out


# ---------------------------------------------------------------------------
# Inference: a proposed `select` for a suite that has none
# ---------------------------------------------------------------------------

_TEST_FILE = re.compile(r"(^|/)(test_[^/]*\.py|[^/]*_test\.py|tests\.py)$")


def infer_modules(files: Iterable[str], workdir: str = "") -> dict[str, dict[str, list[str]]]:
    """Modules for the code under ``workdir``: what ``--propose`` writes as a ``select`` block.

    - Python: each Django app (a directory with ``apps.py``) and each top-level
      package (``__init__.py`` with no package above it) that has test files.
    - A frontend root (``package.json``): each top-level directory under it, with
      no tests listed, so a change there runs the frontend suite in full.
    """
    files = sorted(f for f in set(files) if _under(f, workdir))
    dirs_with_init = {f.rpartition("/")[0] for f in files if f.endswith("/__init__.py")}
    candidates: set[str] = {f.rpartition("/")[0] for f in files if f.endswith("/apps.py")}
    for directory in dirs_with_init:
        parent = directory.rpartition("/")[0]
        if parent not in dirs_with_init:
            candidates.add(directory)
    modules: dict[str, dict[str, list[str]]] = {}
    for directory in sorted(candidates):
        if not directory or (workdir and not _under(directory, workdir)):
            continue
        tests = [f for f in files if _under(f, directory) and _TEST_FILE.search(f)]
        if not tests:
            continue
        name = directory.rpartition("/")[2]
        globs = [f"{directory}/tests/**"] if any(_under(t, f"{directory}/tests") for t in tests) else []
        globs += [t for t in tests if not _under(t, f"{directory}/tests")]
        modules.setdefault(name if name not in modules else directory.replace("/", "-"),
                           {"paths": [f"{directory}/**"], "tests": globs})
    for root in sorted({f.rpartition("/")[0] for f in files if f.endswith("package.json") and "node_modules" not in f}):
        if not _under(root, workdir):
            continue
        tops = sorted({f[len(root) + 1 if root else 0 :].split("/")[0] for f in files
                       if _under(f, root) and "/" in f[len(root) + 1 if root else 0 :]})
        for top in tops:
            if top in ("node_modules", "dist", "build", "coverage"):
                continue
            directory = f"{root}/{top}" if root else top
            if directory in candidates:
                continue
            modules.setdefault(directory.replace("/", "-"), {"paths": [f"{directory}/**"], "tests": []})
    return modules


# ---------------------------------------------------------------------------
# The CLI: the same choice, from a local checkout, for CI
# ---------------------------------------------------------------------------


def _git(args: list[str], cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def local_repo(path: Path, ref: str = "HEAD") -> Repo:
    """A checkout's files at ``ref`` (tracked files only). ``HEAD`` is read from the working tree."""
    files = [f for f in _git(["ls-tree", "-r", "--name-only", ref], path).splitlines() if f]

    def read(name: str) -> str | None:
        try:
            if ref == "HEAD":
                return (path / name).read_text()
            return _git(["show", f"{ref}:{name}"], path)
        except (OSError, subprocess.CalledProcessError, UnicodeDecodeError):
            return None

    return Repo(files, read)


def changed_files(path: Path, base: str, head: str = "HEAD") -> list[str]:
    """The paths ``head`` changes since it left ``base`` (``git diff base...head``), renames both ways."""
    return [name for name, _ in _diff(path, base, head)]


def removed_files(path: Path, base: str, head: str = "HEAD") -> list[str]:
    """The paths ``head`` deleted since it left ``base``."""
    return [name for name, status in _diff(path, base, head) if status == "D"]


def _diff(path: Path, base: str, head: str) -> list[tuple[str, str]]:
    out = _git(["diff", "--name-status", "--no-renames", f"{base}...{head}"], path)
    return [(line.split("\t", 1)[1], line.split("\t", 1)[0][:1]) for line in out.splitlines() if "\t" in line]


def _load_tests(path: Path, contract: str) -> dict[str, Any]:
    import yaml

    text = (path / contract).read_text()
    return suite_inputs((yaml.safe_load(text) or {}).get("tests") or {})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m forge_runtime.select_tests",
                                     description="Print the tests a change needs: ALL, NONE, or test paths.")
    parser.add_argument("--suite", help="the suite in .agentforge/app.yaml `tests:`")
    parser.add_argument("--base", help="the branch the change targets, such as origin/main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--repo", default=".", type=Path)
    parser.add_argument("--contract", default=".agentforge/app.yaml")
    parser.add_argument("--json", action="store_true", help="print every suite's choice as JSON")
    parser.add_argument("--propose", action="store_true",
                        help="print inferred modules for --suite (or each suite without `select`) as YAML")
    args = parser.parse_args(argv)
    tests = _load_tests(args.repo, args.contract)

    if args.propose:
        import yaml

        repo = local_repo(args.repo, args.head)
        names = [args.suite] if args.suite else [n for n, s in tests.items() if not s.get("select")]
        proposal = {n: {"select": {"modules": infer_modules(repo.files, tests[n]["workdir"])}} for n in names}
        sys.stdout.write(yaml.safe_dump(proposal, sort_keys=False))
        return 0

    if not args.base:
        parser.error("--base is required")
    if args.suite and args.suite not in tests:
        parser.error(f"no suite named '{args.suite}' in {args.contract}; it declares: {', '.join(tests)}")
    result = select(tests, changed_files(args.repo, args.base, args.head), local_repo(args.repo, args.head),
                    base=args.base, removed=removed_files(args.repo, args.base, args.head))
    if args.json:
        sys.stdout.write(json.dumps(result, indent=2) + "\n")
        return 0
    if not args.suite:
        parser.error("--suite is required without --json")
    choice = result["suites"][args.suite]
    print({FULL: "ALL", SKIPPED: "NONE"}.get(choice["mode"]) or " ".join(choice["tests"]))
    print(f"{args.suite}: {choice['mode']}: {choice['reason']}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
