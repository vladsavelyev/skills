"""The files the stats write: each made only once its content is whole, and never in place of anything.

An export is a snapshot of GitHub that may not be had again, and a report reads exports, so nothing that is
at the path is opened, replaced or followed, and whatever stops a command, a file at the path is all of it."""

import os
import secrets
from pathlib import Path

from .errors import Refusal


def refuse_existing(path: str) -> None:
    """Refuse `path` before the work that would make its content, rather than after; `publish` refuses it
    again, as something may have made it meanwhile."""
    if os.path.lexists(path):
        raise _exists(path)


def publish(path: str, text: str) -> None:
    """Make `path`, holding `text` as UTF-8, with the mode any new file gets. It is written whole beside
    `path`, as `.<name>.<random>.partial`, and then linked to `path`: link(2) makes the name in one step, and
    never in place of an entry, a symlink's included. A command killed before then leaves nothing at `path`,
    and at most that dot-file beside it."""
    data = text.encode("utf-8")
    target = Path(path)
    staging = target.with_name(f".{target.name}.{secrets.token_hex(4)}.partial")
    fd = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            # Without it a crash can keep the new name and lose the data, leaving `path` empty.
            os.fsync(f.fileno())
        try:
            os.link(staging, target)
        except FileExistsError:
            raise _exists(path) from None
    finally:
        os.unlink(staging)


def _exists(path: str) -> Refusal:
    return Refusal(f"Refusing to write to {path}: it exists. Pass a new path, or remove it first.")
