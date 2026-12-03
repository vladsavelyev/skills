import os
from pathlib import Path


def within(path: str, folder: str) -> bool:
    """Whether `path` is `folder` or inside it, once both have their symlinks resolved."""
    return Path(os.path.realpath(path)).is_relative_to(os.path.realpath(folder))
