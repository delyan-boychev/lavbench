"""Environment images and locks for tests, without nanoColab or the package index."""

import hashlib

TEST_ENVIRONMENT_IMAGE = "registry.test/nanocolab/environments@sha256:" + "0" * 64


def fake_lock(pins, required, python_version):
    """A hashed lock shaped like the resolver's, without asking the package index."""
    lines = ["--index-url https://pypi.org/simple"]
    named = {pin.name: pin.version for pin in pins}
    for name, version in required:
        named.setdefault(name, version)
    for name, version in sorted(named.items()):
        digest = hashlib.sha256(f"{name}=={version}:{python_version}".encode()).hexdigest()
        lines.append(f"{name}=={version} \\\n    --hash=sha256:{digest}")
    return "\n".join(lines) + "\n"
