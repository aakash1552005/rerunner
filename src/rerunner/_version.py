"""Package version resolution."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version
from pathlib import Path
import tomllib

_FALLBACK_VERSION = "0.3.12"


def get_version() -> str:
    """Resolve package version from source pyproject.toml or installed metadata."""
    pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            project = data.get("project", {})
            project_name = project.get("name")
            project_version = project.get("version")
            if project_name == "rerunner" and isinstance(project_version, str) and project_version:
                return project_version
        except (OSError, tomllib.TOMLDecodeError):
            pass

    try:
        return _dist_version("rerunner")
    except PackageNotFoundError:
        return _FALLBACK_VERSION


__version__: str = get_version()
