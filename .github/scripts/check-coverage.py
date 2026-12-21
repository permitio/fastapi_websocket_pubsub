"""Report public exports and check changed lines on the PR merge commit."""
# ruff: noqa: INP001 - Standalone CI command, not a Python package.

import ast
import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

MINIMUM_PERCENT = 80


def git(*args: str) -> str:
    """Read a diff or a file from the first parent of the PR merge commit."""
    executable = shutil.which("git")
    if executable is None:
        msg = "Git is required to compare the PR to its base."
        raise FileNotFoundError(msg)
    return subprocess.run(  # noqa: S603 - fixed Git subcommands, no shell
        [executable, *args],
        capture_output=True,
        check=True,
        text=True,
    ).stdout


def public_exports(source: str) -> set[str]:
    """Read the package export list without importing code from the base branch."""
    exports: set[str] = set()
    for node in ast.parse(source).body:
        if isinstance(node, ast.ImportFrom):
            exports.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets
        ):
            return set(ast.literal_eval(node.value))
    return {name for name in exports if not name.startswith("_")}


def changed_lines(package: str) -> dict[str, set[int]]:
    """Collect added line numbers from zero-context Git hunks."""
    diff = git("diff", "--no-prefix", "--no-renames", "-U0", "HEAD^1", "HEAD", "--", package)
    result: dict[str, set[int]] = {}
    current = ""
    for line in diff.splitlines():
        if line.startswith("+++ "):
            current = line[4:]
            continue
        match = re.match(r"@@ -[\d,]+ \+(\d+)(?:,(\d+))? @@", line)
        if match and current.endswith(".py"):
            start = int(match[1])
            result.setdefault(current, set()).update(range(start, start + int(match[2] or 1)))
    return result


def main(report: Path) -> None:
    """Compare exports and fail when the coverage data is missing or below target."""
    name = tomllib.loads(Path("pyproject.toml").read_text())["project"]["name"]
    package = name.replace("-", "_")
    entry = Path(package, "__init__.py")
    before = public_exports(git("show", f"HEAD^1:{entry}"))
    after = public_exports(entry.read_text())
    print(f"Public exports added: {sorted(after - before)}")  # noqa: T201 - CI report
    if removed := before - after:
        print(f"::warning::Breaking public export removals: {sorted(removed)}")  # noqa: T201

    files = json.loads(report.read_text())["files"]
    if not files:
        msg = "Coverage report contains no files."
        raise SystemExit(msg)
    covered = 0
    missed = 0
    for filename, lines in changed_lines(package).items():
        if filename not in files:
            msg = f"Coverage report omitted changed file {filename}."
            raise SystemExit(msg)
        covered += len(lines.intersection(files[filename]["executed_lines"]))
        missed += len(lines.intersection(files[filename]["missing_lines"]))
    total = covered + missed
    print(f"Changed statements covered: {covered} of {total}.")  # noqa: T201 - CI report
    if covered * 100 < MINIMUM_PERCENT * total:
        msg = f"Changed statement coverage must be at least {MINIMUM_PERCENT}%."
        raise SystemExit(msg)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
