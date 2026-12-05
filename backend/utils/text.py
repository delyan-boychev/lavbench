"""Text helpers: Bulgarian transliteration, file and folder names, and run log tails."""

from __future__ import annotations

import re
import unicodedata

from unidecode import unidecode
from werkzeug.utils import secure_filename

_BULGARIAN_TO_LATIN = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "h",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "sht",
    "ъ": "a",
    "ь": "y",
    "ю": "yu",
    "я": "ya",
}

FOLDER_NAME_MAX_LENGTH = 40
FOLDER_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
# The workspace root also holds the shared Hugging Face folders
RESERVED_FOLDER_NAMES = frozenset({"models", "datasets"})
DEFAULT_FOLDER_NAME = "task"
DOWNLOAD_NAME_MAX_LENGTH = 200
DOWNLOAD_EXTENSION_MAX_LENGTH = 16
DEFAULT_DOWNLOAD_NAME = "download"


def transliterate_bulgarian(text: str) -> str:
    """Lower-case the text and spell Bulgarian letters in Latin."""
    if not text:
        return ""
    return "".join(_BULGARIAN_TO_LATIN.get(c, c) for c in text.lower())


def _latin(text: str) -> str:
    """The text in ASCII, Bulgarian spelt as ``transliterate_bulgarian`` does but keeping case."""
    letters: list[str] = []
    for c in text:
        latin = _BULGARIAN_TO_LATIN.get(c.lower())
        letters.append(c if latin is None else latin.capitalize() if c.isupper() else latin)
    return unidecode("".join(letters))


def sanitize_filename_part(text: str) -> str:
    """One name segment in ASCII letters, digits, ``-`` and single ``_``, or ``unnamed``."""
    return re.sub(r"[^A-Za-z0-9-]+", "_", _latin(text)).strip("_") or "unnamed"


def download_filename(name: str) -> str:
    """A safe attachment name that keeps the extension: ``train.csv`` stays ``train.csv``."""
    safe = secure_filename(_latin(name))
    stem, dot, extension = safe.rpartition(".")
    if not dot or len(extension) > DOWNLOAD_EXTENSION_MAX_LENGTH:
        stem, extension = safe, ""
    suffix = f".{extension}" if extension else ""
    stem = stem[: DOWNLOAD_NAME_MAX_LENGTH - len(suffix)].rstrip("._-")
    return f"{stem or DEFAULT_DOWNLOAD_NAME}{suffix}"


def task_folder_name(title: str) -> str:
    """Derive a workspace folder name such as ``image-classification`` from a task title."""
    slug = re.sub(r"[^a-z0-9]+", "-", transliterate_bulgarian(title)).strip("-")
    slug = slug[:FOLDER_NAME_MAX_LENGTH].strip("-")
    if not slug or slug in RESERVED_FOLDER_NAMES:
        return DEFAULT_FOLDER_NAME
    return slug


def numbered_folder_name(name: str, number: int) -> str:
    """``name-<number>``, trimming the name so the result stays within the length limit."""
    suffix = f"-{number}"
    return f"{name[: FOLDER_NAME_MAX_LENGTH - len(suffix)].rstrip('-')}{suffix}"


def is_valid_folder_name(name: str) -> bool:
    return (
        len(name) <= FOLDER_NAME_MAX_LENGTH
        and bool(FOLDER_NAME_RE.fullmatch(name))
        and name not in RESERVED_FOLDER_NAMES
    )


_RESERVED_PART = re.compile(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?")


def is_safe_path(path: str) -> bool:
    """The path rules nanoColab applies to every package entry (``asset_zip.safe_path``)."""
    if (
        not path
        or len(path) > 512
        or unicodedata.normalize("NFC", path) != path
        or "\\" in path
        or ":" in path
        or any(ord(c) < 32 or ord(c) == 127 for c in path)
    ):
        return False
    return all(
        part
        and not part.startswith(".")
        and not part.endswith((".", " "))
        and not _RESERVED_PART.fullmatch(part)
        for part in path.split("/")
    )


LOG_CUT_MARKER = "[Earlier output was cut; only the end of the log is kept]"


def keep_log_tail(text: str, limit: int, *, cut: bool = False) -> str:
    """Keep the end of a run log within *limit* characters, first line saying the start was cut."""
    if text.startswith(LOG_CUT_MARKER + "\n"):
        text, cut = text[len(LOG_CUT_MARKER) + 1 :], True
    if not cut and len(text) <= limit:
        return text
    # The end holds the final traceback and the watchdog's reason
    keep = max(limit - len(LOG_CUT_MARKER) - 1, 1)
    return f"{LOG_CUT_MARKER}\n{text[-keep:]}"
