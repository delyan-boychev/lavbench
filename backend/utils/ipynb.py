"""Jupyter notebook cell helpers (ipynb JSON and raw cells)."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from typing import Any


def wrap_raw_code_cells(code_storage_path: str | None) -> bytes | None:
    """Wrap a raw code_cells JSON array file into notebook format without parsing.

    Streams the file 64KB at a time to avoid loading the entire cells file
    into memory (prevents OOM for large submissions).

    Returns notebook bytes, or None if the file is missing or not a valid array.
    """
    if not code_storage_path or not os.path.exists(code_storage_path):
        return None

    with open(code_storage_path, "rb") as f:
        start = f.read(1)
        f.seek(-1, os.SEEK_END)
        end = f.read(1)
        if start != b"[" or end != b"]":
            return None

    try:
        with (
            tempfile.NamedTemporaryFile(delete=True, suffix=".ipynb") as tmp,
            open(code_storage_path, "rb") as cf,
        ):
            tmp.write(b'{"cells":')
            shutil.copyfileobj(cf, tmp)
            tmp.write(
                b',"metadata":{"language_info":{"name":"python"}},"nbformat":4,"nbformat_minor":2}'
            )
            tmp.flush()
            tmp.seek(0)
            return tmp.read()
    except Exception:
        return None


def cells_to_ipynb_json(cells_data: list[Any], indent: int | None = None) -> str:
    ipynb_cells = []
    for c in cells_data:
        if isinstance(c, dict):
            source_lines = c.get("source", "")
            cell_type = c.get("type", "code") or c.get("cell_type", "code")
        else:
            source_lines = str(c)
            cell_type = "code"

        if isinstance(source_lines, str):
            source_lines = [line + "\n" for line in source_lines.splitlines()]
        ipynb_cells.append(
            {
                "cell_type": cell_type,
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": source_lines,
            }
        )

    notebook_json = {
        "cells": ipynb_cells,
        "metadata": {"language_info": {"name": "python"}},
        "nbformat": 4,
        "nbformat_minor": 2,
    }
    return json.dumps(notebook_json, indent=indent)


def notebook_cells(notebook: dict[str, Any]) -> list[dict[str, Any]]:
    """The cells of a parsed notebook in the shape the cell picker shows."""
    cells = []
    for idx, cell in enumerate(notebook.get("cells", [])):
        source = cell.get("source", [])
        cells.append(
            {
                "id": idx,
                "type": cell.get("cell_type", "code"),
                "source": "".join(source) if isinstance(source, list) else source,
            }
        )
    return cells


# A preview shows enough of a cell's saved output to recognise it, never a whole log
OUTPUT_PREVIEW_CHARS = 2000


def _text(value: Any) -> str:
    return "".join(map(str, value)) if isinstance(value, list) else str(value or "")


def output_text(cell: dict[str, Any]) -> str:
    """The text of a code cell's saved outputs (streams, plain results and errors), shortened."""
    parts = []
    for output in cell.get("outputs") or []:
        if not isinstance(output, dict):
            continue
        if output.get("output_type") == "stream":
            parts.append(_text(output.get("text")))
        elif output.get("output_type") == "error":
            parts.append(f"{output.get('ename', '')}: {output.get('evalue', '')}\n")
        elif isinstance(output.get("data"), dict) and "text/plain" in output["data"]:
            parts.append(_text(output["data"]["text/plain"]) + "\n")
    text = "".join(parts).rstrip("\n")
    if len(text) > OUTPUT_PREVIEW_CHARS:
        return text[:OUTPUT_PREVIEW_CHARS] + "\n..."
    return text


def preview_cells(notebook: dict[str, Any]) -> list[dict[str, Any]]:
    """The code cells of a notebook with their saved outputs, for a read-only preview."""
    cells = notebook.get("cells", [])
    return [
        {**cell, "output": output_text(cells[cell["id"]]) or None}
        for cell in notebook_cells(notebook)
        if cell["type"] == "code"
    ]
