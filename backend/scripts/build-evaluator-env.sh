#!/bin/sh
# Build the fixed custom-evaluator environment: build-evaluator-env.sh PREFIX REQUIREMENTS
# Used by Dockerfile.worker and by scripts/deploy-worker.sh in local mode.
set -eu

prefix="$1"
requirements="$2"
python="${PYTHON:-python3}"

hash="$("$python" -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$requirements")"
if [ -x "$prefix/bin/python" ] && [ "$(cat "$prefix/requirements.sha256" 2>/dev/null)" = "$hash" ]; then
  echo "Evaluator environment at $prefix is up to date"
  exit 0
fi
if [ -e "$prefix" ] && [ ! -f "$prefix/pyvenv.cfg" ]; then
  echo "Refusing to replace $prefix: it is not a virtual environment" >&2
  exit 1
fi

"$python" -m venv --clear "$prefix"
"$prefix/bin/pip" install --no-cache-dir --disable-pip-version-check --require-hashes -r "$requirements"

# Import every installed package, so a broken environment fails the build, not a scoring run
"$prefix/bin/python" -I - "$requirements" <<'EOF'
import importlib
import importlib.metadata
import re
import sys

pinned = set()
with open(sys.argv[1], encoding="utf-8") as f:
    for line in f:
        match = re.match(r"([A-Za-z0-9._-]+)==", line)
        if match:
            pinned.add(re.sub(r"[-_.]+", "-", match.group(1)).lower())
modules = sorted(
    name
    for name, dists in importlib.metadata.packages_distributions().items()
    if any(re.sub(r"[-_.]+", "-", d).lower() in pinned for d in dists)
    and not name.startswith("_")
)
for name in modules:
    importlib.import_module(name)
print("Evaluator environment imports:", ", ".join(modules))
EOF

echo "$hash" > "$prefix/requirements.sha256"
