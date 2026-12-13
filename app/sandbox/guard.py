"""Path and environment safety for anything that touches the sandbox.

safe_path() is the single gate every file-reading or file-writing tool goes through:
- relative paths only; no drive letters, no absolute paths, no NUL bytes,
- the resolved path (symlinks followed) must stay inside the allowed root,
- no VCS / credential / environment directories,
- no file whose name matches a secret pattern (.env, *.pem, id_rsa, ...).
"""

import fnmatch
import os
from pathlib import Path, PureWindowsPath

SECRET_PATTERNS = (
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.kdbx",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "*.ppk",
    "*secret*", "*credential*", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
)
DENIED_DIRS = frozenset({".git", ".ssh", ".aws", ".gnupg", ".venv", "venv", "__pycache__", ".pytest_cache"})
SECRET_ENV = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH")


class PathDenied(Exception):
    pass


def is_secret_name(name: str) -> bool:
    lower = name.lower()
    return any(fnmatch.fnmatch(lower, pat) for pat in SECRET_PATTERNS)


def safe_path(root: Path, relative: str) -> Path:
    if not relative or "\x00" in relative:
        raise PathDenied("empty or invalid path")
    # Judge the path the same way on every OS: a backslash is a separator (so "..\\.." is a traversal on
    # Linux too) and a drive letter ("C:/...", "C:x") is absolute even where Path() would call it relative.
    normalized = relative.replace("\\", "/")
    candidate = Path(normalized)
    if candidate.is_absolute() or normalized.startswith("/") or PureWindowsPath(relative).drive:
        raise PathDenied(f"absolute paths are not allowed: {relative!r}")
    root_resolved = root.resolve()
    full = (root_resolved / candidate).resolve()
    if not full.is_relative_to(root_resolved):
        raise PathDenied(f"path escapes the sandbox: {relative!r}")
    parts = full.relative_to(root_resolved).parts
    if any(p in DENIED_DIRS for p in parts):
        raise PathDenied(f"access to {relative!r} is denied (protected directory)")
    if any(is_secret_name(p) for p in parts):
        raise PathDenied(f"access to {relative!r} is denied (secret-pattern path)")
    return full


def scrubbed_env() -> dict[str, str]:
    """Environment for sandbox subprocesses: no API keys, tokens or passwords."""
    return {k: v for k, v in os.environ.items() if not any(s in k.upper() for s in SECRET_ENV)}
