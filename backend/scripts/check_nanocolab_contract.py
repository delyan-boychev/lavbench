"""Compare the vendored nanoColab contract with nanoColab's copy, ignoring order and formatting."""

from __future__ import annotations

import argparse
import difflib
import json
import sys
from pathlib import Path
from typing import Any

SNAPSHOT = Path(__file__).resolve().parents[1] / "tests" / "contracts" / "nanocolab-v1.openapi.json"
MAX_DIFF_LINES = 200


def normalise(value: Any) -> Any:
    """The contract without its trivial orderings: object keys, and lists of plain values."""
    if isinstance(value, dict):
        return {key: normalise(item) for key, item in value.items()}
    if isinstance(value, list):
        items = [normalise(item) for item in value]
        # Enums, required fields, scopes and problem codes mean the same in any order
        if all(item is None or isinstance(item, str | int | float) for item in items):
            return sorted(items, key=json.dumps)
        return items
    return value


def canonical(path: Path) -> list[str]:
    document = json.loads(path.read_text(encoding="utf-8"))
    return json.dumps(
        normalise(document), indent=2, sort_keys=True, ensure_ascii=False
    ).splitlines()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "upstream", type=Path, help="nanoColab's docs/api/nanocolab-v1.openapi.json"
    )
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT)
    args = parser.parse_args()
    diff = list(
        difflib.unified_diff(
            canonical(args.snapshot), canonical(args.upstream), "snapshot", "nanoColab", lineterm=""
        )
    )
    if not diff:
        print("The nanoColab contract snapshot is current")
        return 0
    print("\n".join(diff[:MAX_DIFF_LINES]))
    if len(diff) > MAX_DIFF_LINES:
        print(f"... and {len(diff) - MAX_DIFF_LINES} more lines")
    print(
        "The nanoColab contract changed: refresh the snapshot (CONTRIBUTING.md, "
        '"The nanoColab contract snapshot")',
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
