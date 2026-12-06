"""Resolve an environment's pinned requirements into the hashed lock nanoColab builds as given."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Any

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from config import Config

PYPI_INDEX_URL = "https://pypi.org/simple"
TORCH_CPU_INDEX_URL = "https://download.pytorch.org/whl/cpu"
# The only packages taken from the PyTorch CPU index, and only when pinned as +cpu
TORCH_PACKAGES = frozenset({"torch", "torchvision", "torchaudio"})
# Python bases are Debian 13 (glibc 2.41), so any manylinux_2_28 wheel runs on them
TARGET_PLATFORM = "x86_64-manylinux_2_28"
MAX_REQUIREMENTS_CHARS = 20_000
MAX_REQUIREMENTS = 200
MAX_DETAIL = 500

_NOT_FOUND = re.compile(r"Because (\S+) was not found in the package registry")
_NO_VERSION = re.compile(r"there is no version of (\S+?)==(\S+?)[ ,]")
_NO_WHEEL = re.compile(r"(\S+?)==(\S+?) has no (?:usable )?wheels?")
_INDEX_DOWN = re.compile(
    r"Failed to fetch|error sending request|dns error|Connection refused|timed out|"
    r"Could not connect|network",
    re.IGNORECASE,
)


class RequirementsError(Exception):
    """The requirements break a rule or do not resolve; ``reason`` is a machine word."""

    def __init__(
        self,
        reason: str,
        detail: str,
        line: int | None = None,
        package: str | None = None,
        unavailable: bool = False,
    ) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail[:MAX_DETAIL]
        self.line = line
        self.package = package
        # The package index could not be asked: the requirements may well be fine
        self.unavailable = unavailable

    def fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {"reason": self.reason, "detail": self.detail}
        if self.line is not None:
            fields["line"] = self.line
        if self.package:
            fields["package"] = self.package
        return fields


@dataclass(frozen=True)
class Pin:
    name: str
    requirement: str
    version: str

    @property
    def cpu_torch(self) -> bool:
        return self.name in TORCH_PACKAGES and Version(self.version).local == "cpu"


def parse_requirements(text: str) -> list[Pin]:
    """Each line must pin one package exactly (``name==version``, extras allowed)."""
    if len(text) > MAX_REQUIREMENTS_CHARS:
        raise RequirementsError(
            "too_long", f"The requirements are longer than {MAX_REQUIREMENTS_CHARS} characters."
        )
    pins: dict[str, Pin] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("-"):
            raise RequirementsError("option", f"'{line}' is an option; list only packages.", number)
        try:
            requirement = Requirement(line)
        except InvalidRequirement:
            raise RequirementsError(
                "invalid", f"'{line}' is not a package requirement.", number
            ) from None
        name = canonicalize_name(requirement.name)
        if requirement.url:
            raise RequirementsError("url", f"'{line}' names a URL or a path.", number, name)
        if requirement.marker:
            raise RequirementsError("marker", f"'{line}' has an environment marker.", number, name)
        specifiers = list(requirement.specifier)
        version = specifiers[0].version if len(specifiers) == 1 else ""
        if len(specifiers) != 1 or specifiers[0].operator != "==" or "*" in version:
            raise RequirementsError(
                "not_pinned", f"'{line}' is not pinned as name==version.", number, name
            )
        try:
            Version(version)
        except InvalidVersion:
            raise RequirementsError(
                "not_pinned", f"'{line}' has an invalid version.", number, name
            ) from None
        if name in pins:
            raise RequirementsError("duplicate", f"'{name}' is listed twice.", number, name)
        pins[name] = Pin(name=name, requirement=str(requirement), version=version)
        if len(pins) > MAX_REQUIREMENTS:
            raise RequirementsError(
                "too_many", f"List at most {MAX_REQUIREMENTS} packages.", number
            )
    return list(pins.values())


def normalized_requirements(text: str) -> str:
    """The requirements as stored: trimmed lines, no trailing blank lines."""
    return "\n".join(line.rstrip() for line in text.strip().splitlines())


def _toml_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _pyproject(pins: list[Pin], python_version: str) -> str:
    """A project whose dependencies are the pins; +cpu torch packages use the CPU index only."""
    lines = [
        "[project]",
        'name = "lavbench-environment"',
        'version = "0"',
        f"requires-python = {_toml_string('>=' + python_version)}",
        "dependencies = [",
        *(f"  {_toml_string(pin.requirement)}," for pin in pins),
        "]",
    ]
    torch = sorted(pin.name for pin in pins if pin.cpu_torch)
    if torch:
        lines += [
            "",
            "[[tool.uv.index]]",
            'name = "pytorch-cpu"',
            f"url = {_toml_string(TORCH_CPU_INDEX_URL)}",
            "explicit = true",
            "",
            "[tool.uv.sources]",
            *(f'{name} = {{ index = "pytorch-cpu" }}' for name in torch),
        ]
    return "\n".join(lines) + "\n"


def _uv_binary() -> str:
    from uv import find_uv_bin

    return str(find_uv_bin())


def _resolve_error(output: str) -> RequirementsError:
    text = output.strip()
    # The resolver's whole explanation on one line; it names the packages involved
    detail = " ".join(text.split()).removeprefix("error: ") or "The requirements did not resolve."
    found = _NOT_FOUND.search(text)
    if found:
        return RequirementsError("not_found", detail, package=canonicalize_name(found.group(1)))
    found = _NO_WHEEL.search(text)
    if found:
        return RequirementsError("no_wheel", detail, package=canonicalize_name(found.group(1)))
    found = _NO_VERSION.search(text)
    if found:
        return RequirementsError(
            "version_not_found", detail, package=canonicalize_name(found.group(1))
        )
    if "No solution found" in text:
        return RequirementsError("conflict", detail)
    if _INDEX_DOWN.search(text):
        return RequirementsError("index_unreachable", detail, unavailable=True)
    return RequirementsError("failed", detail, unavailable=True)


def resolve_lock(pins: list[Pin], required: list[tuple[str, str]], python_version: str) -> str:
    """The hashed lock for the pins plus the base's required packages, wheels only.

    The base's packages go in at their exact versions, so a pin on another version conflicts.
    """
    names = {pin.name for pin in pins}
    extra = [
        Pin(name=canonicalize_name(name), requirement=f"{name}=={version}", version=version)
        for name, version in required
        if canonicalize_name(name) not in names
    ]
    every = extra + pins
    cache_dir = Config.ENVIRONMENT_RESOLVER_CACHE_DIR
    os.makedirs(cache_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lavbench-resolve-") as work:
        project = os.path.join(work, "pyproject.toml")
        with open(project, "w", encoding="utf-8") as handle:
            handle.write(_pyproject(every, python_version))
        output = os.path.join(work, "requirements.lock")
        command = [
            _uv_binary(),
            "pip",
            "compile",
            project,
            "--output-file",
            output,
            "--python-version",
            python_version,
            "--python-platform",
            TARGET_PLATFORM,
            "--no-build",
            "--generate-hashes",
            "--no-header",
            "--no-annotate",
            "--no-config",
            "--index-url",
            PYPI_INDEX_URL,
            "--quiet",
        ]
        # A clean environment: no secrets, no user configuration, the cache LavBench owns
        environment = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": work,
            "UV_CACHE_DIR": cache_dir,
            "UV_NO_PROGRESS": "1",
            "UV_PYTHON_DOWNLOADS": "never",
        }
        try:
            result = subprocess.run(  # noqa: S603
                command,
                capture_output=True,
                text=True,
                timeout=Config.ENVIRONMENT_RESOLVE_TIMEOUT_SECONDS,
                env=environment,
                cwd=work,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RequirementsError(
                "timeout",
                f"Resolving took longer than {Config.ENVIRONMENT_RESOLVE_TIMEOUT_SECONDS} s.",
                unavailable=True,
            ) from None
        except OSError as exc:
            raise RequirementsError("failed", str(exc), unavailable=True) from None
        if result.returncode != 0:
            raise _resolve_error(result.stderr + "\n" + result.stdout)
        with open(output, encoding="utf-8") as handle:
            body = handle.read()
    header = [f"--index-url {PYPI_INDEX_URL}"]
    if any(pin.cpu_torch for pin in pins):
        header.append(f"--extra-index-url {TORCH_CPU_INDEX_URL}")
    return "\n".join(header) + "\n" + body
