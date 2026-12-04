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
    dot-files beside it if it is killed. Every name is taken in the directory as it was opened here, so one renamed
    meanwhile still gets the file, and the staging file is removed once: as `path` is made, or as the command
    stops."""
    name, directory = os.path.basename(path), os.path.dirname(path) or "."
    at = _checked_directory_fd(path, name, directory)
    staging = f".stats.{secrets.token_hex(4)}.partial"
    made = False
    try:
        fd = _staged(path, staging, directory, at)
        try:
            with os.fdopen(fd, "wb") as f:
                _probe_link(path, staging, directory, at)

                def make(text: str) -> None:
                    nonlocal made
                    f.write(text.encode("utf-8"))
                    f.flush()
                    # Without it a crash can keep the new name and lose the data, leaving `path` empty.
                    os.fsync(f.fileno())
                    try:
                        os.link(staging, name, src_dir_fd=at, dst_dir_fd=at)
                    except FileExistsError:
                        raise _exists(path) from None
                    made = True
                    os.unlink(staging, dir_fd=at)

                yield make
        except BaseException as stopped:
            if not made:
                _discard(staging, directory, at, stopped)
            raise
        if not made:
            os.unlink(staging, dir_fd=at)
    finally:
        os.close(at)


def _checked_directory_fd(path: str, name: str, directory: str) -> int:
    if name in ("", ".", ".."):
        raise Refusal(f"Refusing to write to {path}: it names a directory, not a file. Pass a file's path.")
    if os.path.lexists(path):
        raise _exists(path)
    if not os.path.isdir(directory):
        raise Refusal(f"Refusing to write to {path}: its directory {directory} doesn't exist. Make it first.")
    with _refused(path, directory, "won't say how long a name it takes"):
        longest = os.pathconf(directory, "PC_NAME_MAX")
    # -1 when the filesystem sets no limit, as pathconf(3) has it.
    if longest != -1 and (length := len(os.fsencode(name))) > longest:
        raise Refusal(
            f"Refusing to write to {path}: its name is {length} bytes, and {directory} takes names of up to "
            f"{longest}. Pass a shorter one."
        )
    with _refused(path, directory, "won't open"):
        return os.open(directory, os.O_RDONLY | os.O_DIRECTORY)


def _staged(path: str, staging: str, directory: str, at: int) -> int:
    with _refused(path, directory, "won't take a new file"):
        return os.open(staging, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666, dir_fd=at)


def _probe_link(path: str, staging: str, directory: str, at: int) -> None:
    probe = f"{staging}.link"
    with _refused(path, directory, "won't take a hard link, which the stats make their file with"):
        os.link(staging, probe, src_dir_fd=at, dst_dir_fd=at)
    os.unlink(probe, dir_fd=at)


@contextmanager
def _refused(path: str, directory: str, cant: str) -> Iterator[None]:
    """Refuse `path` when a step that proves it can be made fails: `directory`, where it would be made, `cant` do it,
    for the reason the OS gives."""
    try:
        yield
    except OSError as exc:
        raise Refusal(
            f"Refusing to write to {path}: {directory} {cant}: {exc.strerror}. Pass a path in another directory."
        ) from exc


def _discard(staging: str, directory: str, at: int, stopped: BaseException) -> None:
    try:
        os.unlink(staging, dir_fd=at)
    except FileNotFoundError:
        stopped.add_note(f"The file it was writing, {staging} in {directory}, had been removed meanwhile.")


def _exists(path: str) -> Refusal:
    return Refusal(f"Refusing to write to {path}: it exists. Pass a new path, or remove it first.")
