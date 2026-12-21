"""Check that the source and wheel include only the library and distribution metadata."""
# ruff: noqa: INP001 - Standalone CI command.

import tarfile
import tomllib
import zipfile
from pathlib import Path


def check(actual: list[str], expected: set[str], artifact: Path) -> None:
    """Reject duplicate files, missing modules and unexpected contents."""
    if sorted(actual) != sorted(expected):
        difference = sorted(expected.symmetric_difference(actual))
        message = f"{artifact} has duplicate or unexpected contents. Differences: {difference}"
        raise SystemExit(message)


def main() -> None:
    """Require the tracked Python modules and typing marker in both archives."""
    project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
    package = project["name"].replace("-", "_")
    prefix = f"{package}-{project['version']}"
    files = {str(path) for path in Path(package).glob("*.py")}
    files.update({f"{package}/__init__.py", f"{package}/py.typed"})
    metadata = {"WHEEL", "METADATA", "RECORD", "licenses/LICENSE"}
    wheel = Path("dist", f"{prefix}-py3-none-any.whl")
    source = Path("dist", f"{prefix}.tar.gz")
    check([str(p) for p in Path("dist").glob("[!.]*")], {str(wheel), str(source)}, Path("dist"))
    with zipfile.ZipFile(wheel) as archive:
        contents = [member.filename for member in archive.infolist() if not member.is_dir()]
        check(contents, files | {f"{prefix}.dist-info/{item}" for item in metadata}, wheel)
        details = archive.read(f"{prefix}.dist-info/METADATA")
        if b"Provides-Extra: all" not in details or b"tls-cert-refresh-period" in details.lower():
            message = "The wheel must provide [all] without the unavailable TLS dependency."
            raise SystemExit(message)
    with tarfile.open(source) as sdist:
        contents = [item.name for item in sdist if not item.isdir()]
        metadata = {"LICENSE", "README.md", "PKG-INFO", "pyproject.toml", "pyproject.toml.orig"}
        check(contents, {f"{prefix}/{item}" for item in files | metadata}, source)


if __name__ == "__main__":
    main()
