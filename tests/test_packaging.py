import ast
import re
import sys
import tomllib
from importlib.metadata import packages_distributions
from pathlib import Path

import fastapi_websocket_pubsub

PACKAGE = "fastapi_websocket_pubsub"


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def imported_modules() -> set[str]:
    """Collect the top-level modules that the package imports."""
    modules: set[str] = set()
    for path in Path(fastapi_websocket_pubsub.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                modules.add(node.module.partition(".")[0])
            elif isinstance(node, ast.Import):
                modules.update(alias.name.partition(".")[0] for alias in node.names)
    return modules - sys.stdlib_module_names - {PACKAGE}


def test_every_imported_distribution_is_a_declared_dependency() -> None:
    # Not from the metadata: CI also runs the tests without installing the package.
    pyproject = Path(__file__).parents[1] / "pyproject.toml"
    project = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
    declared = {
        normalized(re.split(r"[^\w.-]", requirement, maxsplit=1)[0])
        for requirement in project["dependencies"]
    }
    # Pydantic pins one version of pydantic-core and documents it as part of its own API.
    declared.add("pydantic-core")
    distributions = packages_distributions()
    modules = imported_modules()
    assert "broadcaster" in modules
    for module in modules:
        assert declared & {normalized(name) for name in distributions[module]}, module
