"""The files the stats write: each made only once its content is whole, and never in place of anything.

An export is a snapshot of GitHub that may not be had again, and a report reads exports, so nothing that is
at the path is opened, replaced or followed, and whatever stops a command, a file at the path is all of it."""

import os
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from .errors import Refusal


@contextmanager
def making(path: str) -> Iterator[Callable[[str], None]]:
    """Check that `path` can be made before the work that makes its content, rather than after it, and give the
    function that makes it, holding a text as UTF-8, with the mode any new file gets.

    The text is written whole beside `path`, as `.stats.<random>.partial`, and then linked to `path`: link(2)
    makes the name in one step, and never in place of an entry, a symlink's included. That file is made here,
    up front, and linked once to a name of its own, so a directory that is missing, can't be written, or takes no
    hard links fails before the work too. Whatever stops the command leaves nothing at `path`, and at most those
    dot-files beside it if it is killed."""
    directory = _directory(path)
    staging = os.path.join(directory, f".stats.{secrets.token_hex(4)}.partial")
    fd = os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
    try:
        with os.fdopen(fd, "wb") as f:
            _probe_link(staging, directory)

            def make(text: str) -> None:
                f.write(text.encode("utf-8"))
                f.flush()
                # Without it a crash can keep the new name and lose the data, leaving `path` empty.
                os.fsync(f.fileno())
                try:
                    os.link(staging, path)
                except FileExistsError:
                    raise _exists(path) from None

            yield make
    finally:
        os.unlink(staging)


def _directory(path: str) -> str:
    """The directory `path` would be made in, once `path` is refused if it names a directory, exists, or has a
    name its directory doesn't take."""
    name = os.path.basename(path)
    if name in ("", ".", ".."):
        raise Refusal(f"Refusing to write to {path}: it names a directory, not a file. Pass a file's path.")
    if os.path.lexists(path):
        raise _exists(path)
    directory = os.path.dirname(path) or "."
    if not os.path.isdir(directory):
        raise Refusal(f"Refusing to write to {path}: its directory {directory} doesn't exist. Make it first.")
    longest = os.pathconf(directory, "PC_NAME_MAX")
    if (length := len(os.fsencode(name))) > longest:
        raise Refusal(
            f"Refusing to write to {path}: its name is {length} bytes, and {directory} takes names of up to "
            f"{longest}. Pass a shorter one."
        )
    return directory


def _probe_link(staging: str, directory: str) -> None:
    probe = f"{staging}.link"
    try:
        os.link(staging, probe)
    except OSError as exc:
        exc.add_note(f"Hard-linking a file in {directory} failed, and the stats make their file that way.")
        raise
    os.unlink(probe)


def _exists(path: str) -> Refusal:
    return Refusal(f"Refusing to write to {path}: it exists. Pass a new path, or remove it first.")
