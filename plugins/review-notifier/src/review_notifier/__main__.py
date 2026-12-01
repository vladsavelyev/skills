"""`review-notifier poll`: one poll, a popup for each PR newly waiting on your review.
`review-notifier install`: set up the launchd job that polls every minute (macOS)."""

import argparse
import subprocess
import sys

from . import launchd, poll


def main() -> int:
    parser = argparse.ArgumentParser(prog="review-notifier", description=__doc__)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND", required=True)
    commands.add_parser("poll", help="Poll once (what the launchd job runs)", description=poll.__doc__)
    commands.add_parser("install", help="Install or refresh the launchd job", description=launchd.__doc__)
    args = parser.parse_args()
    try:
        if args.command == "poll":
            poll.poll()
        else:
            launchd.install()
    except (subprocess.CalledProcessError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
