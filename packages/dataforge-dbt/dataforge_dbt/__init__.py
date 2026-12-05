"""dbt integration package for DataForge."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from tomllib import load

__all__ = ["__version__"]


def _package_version() -> str:
    project_file = Path(__file__).resolve().parents[1] / "pyproject.toml"
    if project_file.is_file():
        with project_file.open("rb") as source:
            project = load(source).get("project", {})
        if project.get("name") == "dataforge_07_dbt":
            return str(project["version"])
    try:
        return version("dataforge_07_dbt")
    except PackageNotFoundError:
        return "0+unknown"


__version__ = _package_version()
