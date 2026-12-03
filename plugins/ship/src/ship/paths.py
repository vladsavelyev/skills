import os
from pathlib import Path


def resolved(path: str) -> Path:
    """`path` with its symlinks resolved."""
    return Path(os.path.realpath(path))


def within(path: str, folder: str) -> bool:
    """Whether `path` is `folder` or inside it, once both have their symlinks resolved."""
    return resolved(path).is_relative_to(resolved(folder))
