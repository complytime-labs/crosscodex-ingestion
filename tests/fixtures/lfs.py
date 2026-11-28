"""Reading fixtures stored in Git LFS (see .gitattributes).

A clone without Git LFS checks out a small pointer file in place of each LFS file. A spec that reads one fails
with the remedy instead of a parse error about the pointer's text.
"""

from pathlib import Path

import pytest

LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1"


def read_lfs_fixture(path: Path) -> bytes:
    """The bytes of the LFS fixture at *path*; fails the spec if the checkout holds only its pointer."""
    data = path.read_bytes()
    if data.startswith(LFS_POINTER_PREFIX):
        pytest.fail(f"{path} is a Git LFS pointer, not the file: run `git lfs pull`", pytrace=False)
    return data
