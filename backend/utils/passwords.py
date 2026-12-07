"""Password hashing: argon2id for every new hash, while older werkzeug hashes still verify."""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from werkzeug.security import check_password_hash

# OWASP Password Storage Cheat Sheet: argon2id with 19 MiB, 2 iterations and 1 lane
_HASHER = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)
_ARGON2_PREFIX = "$argon2"

# An unknown username is checked against this, so it costs the same as a real account
DUMMY_HASH = _HASHER.hash("lavbench-timing-equalizer")


def hash_password(password: str) -> str:
    return _HASHER.hash(password)


def verify_password(stored: str, password: str) -> bool:
    """Whether the password matches the stored hash, argon2id or an older werkzeug one."""
    if not stored.startswith(_ARGON2_PREFIX):
        return check_password_hash(stored, password)
    try:
        return _HASHER.verify(stored, password)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(stored: str) -> bool:
    """Whether a verified hash should be replaced: an older method or other parameters."""
    return not stored.startswith(_ARGON2_PREFIX) or _HASHER.check_needs_rehash(stored)
