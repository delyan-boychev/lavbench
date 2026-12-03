"""Deterministic workspace package of an environment: one folder per task."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import tempfile
import zipfile
from dataclasses import dataclass

from config import Config
from models import Task
from schemas.environment import GIB
from utils.error_utils import format_size
from utils.files import file_sha256, task_file_visibility
from utils.json_utils import safe_json_loads
from utils.text import is_safe_path, is_valid_folder_name

BUILDER_VERSION = 1
SOLUTION_NOTEBOOK = "solution.ipynb"
SUBMISSION_PARQUET = "submission.parquet"
MAX_ENTRIES = 2000
MAX_EXPORT_PATHS = 16
FIXED_TIME = (1980, 1, 1, 0, 0, 0)
FILE_MODE = 0o100644 << 16
CHUNK = 1024 * 1024


class PackageError(Exception):
    """The package cannot be built; ``code`` is an ``ERR_*`` code shown to admins.

    ``fields`` are what the error text interpolates (``limit``, ``detail``, ``folder``,
    ``reason``).
    """

    def __init__(self, code: str, message: str, limit: str | None = None, **fields: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.fields = {**fields, **({"limit": limit} if limit is not None else {})}

    @property
    def limit(self) -> str | None:
        return self.fields.get("limit")


@dataclass(frozen=True)
class PackageEntry:
    """A stored file to ship as ``arcname``."""

    arcname: str
    source: str
    size: int


@dataclass(frozen=True)
class BuiltPackage:
    path: str
    sha256: str
    size: int
    version: str


def file_entry(arcname: str, source: str) -> PackageEntry:
    return PackageEntry(arcname, source, os.path.getsize(source))


def solution_path(task: Task) -> str:
    return f"{task.folder_name}/{SOLUTION_NOTEBOOK}"


def submission_path(task: Task) -> str:
    return f"{task.folder_name}/{SUBMISSION_PARQUET}"


def export_paths(tasks: list[Task]) -> list[str]:
    """The files LavBench reads back: every task's notebook, plus the Parquet of file tasks."""
    paths = [solution_path(task) for task in tasks]
    paths.extend(submission_path(task) for task in tasks if task.is_file_mode)
    return sorted(paths)


def check_folders(tasks: list[Task]) -> None:
    folders: set[str] = set()
    for task in tasks:
        folder = task.folder_name
        if not folder or not is_valid_folder_name(folder):
            raise PackageError(
                "ERR_TASK_FOLDER_INVALID", f"The task {task.title} has no valid folder name."
            )
        if folder in folders:
            raise PackageError("ERR_TASK_FOLDER_TAKEN", f"Two tasks use the folder {folder}.")
        folders.add(folder)


def public_entries(task: Task) -> list[PackageEntry]:
    """The starter notebook and the public files of one task; hidden files never ship."""
    folder = task.folder_name
    entries: list[PackageEntry] = []
    names: set[str] = set()
    if task.baseline_notebook_path and os.path.isfile(task.baseline_notebook_path):
        entries.append(file_entry(solution_path(task), task.baseline_notebook_path))
        names.add(SOLUTION_NOTEBOOK)
    upload_dir = os.path.join(Config.UPLOAD_FOLDER, f"task_{task.id}")
    for item in safe_json_loads(task.files, []):
        filename = str(item.get("filename") or "")
        saved_name = os.path.basename(str(item.get("saved_name") or ""))
        if task_file_visibility(item) != "public" or not saved_name:
            continue
        if filename.casefold() in names:
            continue
        source = os.path.join(upload_dir, saved_name)
        if os.path.isfile(source):
            entries.append(file_entry(f"{folder}/{filename}", source))
            names.add(filename.casefold())
    return entries


@dataclass(frozen=True)
class PackagePlan:
    """What the package would hold, from the task files alone."""

    public: list[PackageEntry]

    @property
    def file_count(self) -> int:
        return len(self.public)

    @property
    def total_bytes(self) -> int:
        return sum(entry.size for entry in self.public)


def check_caps(file_count: int, total_bytes: int) -> None:
    """2,000 entries and ``NANOCOLAB_PACKAGE_MAX_BYTES``; ``detail`` gives the value."""
    if file_count > MAX_ENTRIES:
        raise PackageError(
            "ERR_ENVIRONMENT_PACKAGE_TOO_LARGE",
            f"The package would hold {file_count} files, more than {MAX_ENTRIES}.",
            limit=str(MAX_ENTRIES),
            detail=str(file_count),
            reason="package_files",
        )
    if total_bytes > Config.NANOCOLAB_PACKAGE_MAX_BYTES:
        limit = format_size(Config.NANOCOLAB_PACKAGE_MAX_BYTES)
        raise PackageError(
            "ERR_ENVIRONMENT_PACKAGE_TOO_LARGE",
            f"The package would be {format_size(total_bytes)}, larger than {limit}.",
            limit=limit,
            detail=format_size(total_bytes),
            reason="package_size",
        )


def check_projected(
    tasks: list[Task],
    task: Task,
    *,
    public_file: tuple[str, str] | None = None,
) -> None:
    """The package caps as they would be after one change.

    ``tasks`` are the owner's tasks after the change (a moved task included);
    ``public_file`` is ``(filename, path)`` of a public file the task would hold.
    """
    entries = [entry for each in tasks for entry in public_entries(each)]
    if public_file is not None:
        arcname = f"{task.folder_name}/{public_file[0]}"
        entries = [e for e in entries if e.arcname != arcname]
        entries.append(file_entry(arcname, public_file[1]))
    check_caps(len(entries), sum(e.size for e in entries))


def package_plan(tasks: list[Task]) -> PackagePlan:
    """The structure and caps checks of a package."""
    if len(export_paths(tasks)) > MAX_EXPORT_PATHS:
        raise PackageError(
            "ERR_ENVIRONMENT_TOO_MANY_TASKS",
            f"Workspaces read back at most {MAX_EXPORT_PATHS} files: one per notebook "
            "task and two per file task.",
            limit=str(MAX_EXPORT_PATHS),
        )
    check_folders(tasks)
    public = [entry for task in tasks for entry in public_entries(task)]
    for entry in public:
        if not is_safe_path(entry.arcname):
            raise PackageError(
                "ERR_ENVIRONMENT_PACKAGE_FAILED",
                f"The file name {entry.arcname} is not allowed in a workspace.",
            )
    plan = PackagePlan(public)
    if not plan.file_count:
        raise PackageError(
            "ERR_ENVIRONMENT_PACKAGE_EMPTY",
            "There are no task files to package for the workspaces.",
        )
    check_caps(plan.file_count, plan.total_bytes)
    return plan


def package_entries(tasks: list[Task]) -> list[PackageEntry]:
    """Every task's folder; call after ``package_plan`` passed."""
    entries = [entry for task in tasks for entry in public_entries(task)]
    check_caps(len(entries), sum(entry.size for entry in entries))
    return sorted(entries, key=lambda entry: entry.arcname)


def data_gib(plan: PackagePlan) -> int:
    """The task data's size in whole GiB, rounded up."""
    return math.ceil(plan.total_bytes / GIB)


def fingerprint(plan: PackagePlan) -> str:
    """Cheap change detector: public files by name, size and mtime, so nothing is hashed."""
    listing = []
    for entry in plan.public:
        status = os.stat(entry.source)
        listing.append([entry.arcname, entry.source, entry.size, status.st_mtime_ns])
    payload = json.dumps([BUILDER_VERSION, listing]).encode()
    return hashlib.sha256(payload).hexdigest()


def content_version(entries: list[PackageEntry]) -> str:
    """``lb-<12 hex>-v<builder>`` over the sorted ``<sha256>  <path>`` lines."""
    lines = "".join(f"{file_sha256(e.source)}  {e.arcname}\n" for e in entries)
    digest = hashlib.sha256(lines.encode()).hexdigest()
    return f"lb-{digest[:12]}-v{BUILDER_VERSION}"


def build(entries: list[PackageEntry], version: str, directory: str) -> BuiltPackage:
    """Write a ZIP_STORED archive (ZIP64 when needed) with fixed timestamps and modes,
    streaming each entry, then hash it."""
    os.makedirs(directory, mode=0o700, exist_ok=True)
    handle, path = tempfile.mkstemp(prefix="environment-", suffix=".zip", dir=directory)
    os.close(handle)
    try:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED, allowZip64=True) as archive:
            for entry in entries:
                info = zipfile.ZipInfo(entry.arcname, date_time=FIXED_TIME)
                info.compress_type = zipfile.ZIP_STORED
                info.external_attr = FILE_MODE
                info.create_system = 3
                # A known size lets zipfile write the ZIP64 header up front for large files
                info.file_size = entry.size
                with open(entry.source, "rb") as source, archive.open(info, "w") as target:
                    shutil.copyfileobj(source, target, CHUNK)
        size = os.path.getsize(path)
        if size > Config.NANOCOLAB_PACKAGE_MAX_BYTES:
            limit = format_size(Config.NANOCOLAB_PACKAGE_MAX_BYTES)
            raise PackageError(
                "ERR_ENVIRONMENT_PACKAGE_TOO_LARGE",
                f"The package is {format_size(size)}, larger than {limit}.",
                limit=limit,
                detail=format_size(size),
                reason="package_size",
            )
        sha256 = file_sha256(path)
    except BaseException:
        os.unlink(path)
        raise
    return BuiltPackage(path=path, sha256=sha256, size=size, version=version)
