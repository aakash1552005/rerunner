"""Package version resolution."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _dist_version
from pathlib import Path
import tomllib

_FALLBACK_VERSION = "0.3.12"


def get_version() -> str:
    """Resolve package version from distribution metadata or pyproject.toml."""
    try:
        return _dist_version("rerunner")
    except PackageNotFoundError:
        pyproject_path = Path(__file__).resolve().parents[2] / "pyproject.toml"
        if pyproject_path.is_file():
            try:
                data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
                project_version = data.get("project", {}).get("version")
                if isinstance(project_version, str) and project_version:
                    return project_version
            except (OSError, tomllib.TOMLDecodeError):
                pass
        return _FALLBACK_VERSION


__version__: str = get_version()
