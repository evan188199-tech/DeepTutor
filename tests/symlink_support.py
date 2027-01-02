"""Filesystem helpers for tests that require symbolic links."""

from pathlib import Path

import pytest


def symlink_or_skip(link: Path, target: Path, *, target_is_directory: bool = False) -> None:
    """Skip only Windows ERROR_PRIVILEGE_NOT_HELD. Other I/O failures are real."""
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip("This Windows user cannot create symbolic links.")
