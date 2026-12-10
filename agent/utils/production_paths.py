"""Reusable fail-closed confinement for Production Studio owner files."""
from __future__ import annotations

import os
import stat
from pathlib import Path, PurePosixPath, PureWindowsPath


class PathConfinementError(ValueError):
    """A path cannot be proven to be a regular file below its approved root."""


def normalize_relative_path(value: str) -> str:
    """Return a portable relative path, rejecting traversal and Windows tricks."""
    if not isinstance(value, str) or not value or "\x00" in value:
        raise PathConfinementError("Path evidence is missing or invalid.")
    portable = value.replace("\\", "/")
    windows = PureWindowsPath(value)
    posix = PurePosixPath(portable)
    if windows.is_absolute() or windows.drive or posix.is_absolute():
        raise PathConfinementError("Absolute paths are not accepted.")
    raw_parts = portable.split("/")
    parts = posix.parts
    if not parts or any(part in ("", ".", "..") for part in raw_parts):
        raise PathConfinementError("Traversal and ambiguous path segments are not accepted.")
    if any(":" in part for part in parts):
        raise PathConfinementError("Windows drive and alternate data stream syntax is not accepted.")
    return "/".join(parts)


def relative_evidence(root: Path, path: Path) -> str:
    """Derive safe persisted evidence from a trusted absolute record path."""
    root = Path(root).absolute()
    path = Path(path).absolute()
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise PathConfinementError("Path is outside its approved root.") from exc
    return normalize_relative_path(relative.as_posix())


def confined_regular_file(root: Path, relative_path: str, *, must_exist: bool = True) -> Path:
    """Resolve one regular non-link file without permitting an owner-root escape.

    This is read-only. Callers must invoke it again immediately before any future
    mutation; Task 11B intentionally has no unlink primitive.
    """
    relative = normalize_relative_path(relative_path)
    root = Path(root).resolve(strict=True)
    candidate = root.joinpath(*relative.split("/"))
    if candidate == root:
        raise PathConfinementError("The approved root is never a file target.")

    current = root
    for part in relative.split("/"):
        current = current / part
        if current.exists() or current.is_symlink():
            if current.is_symlink():
                raise PathConfinementError("Symbolic links are not accepted.")
            try:
                attributes = current.stat(follow_symlinks=False).st_file_attributes
            except (AttributeError, OSError):
                attributes = 0
            if attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                raise PathConfinementError("Reparse points are not accepted.")

    parent = candidate.parent.resolve(strict=True)
    try:
        parent.relative_to(root)
    except ValueError as exc:
        raise PathConfinementError("Resolved path escapes its approved root.") from exc

    if not candidate.exists():
        if must_exist:
            raise PathConfinementError("Expected file is absent.")
        return candidate
    resolved = candidate.resolve(strict=True)
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise PathConfinementError("Resolved path escapes its approved root.") from exc
    mode = os.stat(resolved, follow_symlinks=False).st_mode
    if not stat.S_ISREG(mode):
        raise PathConfinementError("Only regular files are supported.")
    return resolved
