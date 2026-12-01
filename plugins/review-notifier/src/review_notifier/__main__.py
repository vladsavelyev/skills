"""`review-notifier poll --login <login>`: one poll, a popup for each PR newly waiting on that account's review.
`review-notifier install`: set up the launchd job that polls every minute for gh's active account (macOS)."""

import argparse
import functools
import logging

from . import launchd, poll

log = logging.getLogger("review_notifier")


class StampedFormatter(logging.Formatter):
    """Stamps every line of a record, a traceback's too, so each line of the log says when."""

    def format(self, record: logging.LogRecord) -> str:
        stamp = self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z")
        return "\n".join(f"{stamp} {line}" for line in super().format(record).splitlines())


def main() -> int:
    parser = argparse.ArgumentParser(prog="review-notifier", description=__doc__)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    poll_command = commands.add_parser("poll", help="Poll once (what the launchd job runs)", description=poll.__doc__)
    poll_command.add_argument("--login", required=True, help="the GitHub account whose review requests to watch")
    commands.add_parser("install", help="Install or refresh the launchd job", description=launchd.__doc__)
    args = parser.parse_args()
    handler = logging.StreamHandler()
    handler.setFormatter(StampedFormatter("%(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    try:
        if args.command == "poll":
            poll.poll(poll.STATE_DIR / f"{args.login}.json", functools.partial(poll.snapshot, args.login))
        else:
            launchd.install()
    except Exception as exc:
        # The log is the job's only reader: a failure the code raises on purpose is its message,
        # anything else also gets its traceback.
        log.error("Error: %s", exc, exc_info=not isinstance(exc, RuntimeError))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
