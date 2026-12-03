"""Application version, read once from backend/pyproject.toml, plus the image's build id."""

from __future__ import annotations

import tomllib
from pathlib import Path

from config import Config

# The single source of the version: /api/health and the OpenAPI document both report it
PYPROJECT_PATH = Path(__file__).resolve().parent.parent / "pyproject.toml"


def _get_version() -> str:
    with PYPROJECT_PATH.open("rb") as f:
        return str(tomllib.load(f)["project"]["version"])


__version__ = _get_version()
# The build id goes in a PEP 440 local version label, so releases still compare equal
BUILD_VERSION = f"{__version__}+{Config.LAVBENCH_BUILD}" if Config.LAVBENCH_BUILD else __version__
