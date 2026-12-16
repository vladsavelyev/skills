"""`fleet [--apply]`: check (or sync) the hosts' Claude Code setup against this machine's.
`fleet key`: rotate the AI gateway key and all its mirrors on every machine.
`fleet set KEY`: give one ~/.claude/settings.json key and its mirrors a new value on every machine."""

import argparse
import sys

from . import setkey, sync, validators
from .shell import ToolMissing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fleet", description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Fix the drift instead of only reporting it")
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    commands.add_parser(
        "key",
        help="Rotate the AI gateway key and all its mirrors (Claude, Codex, T3, OpenCode) on every machine",
        description=f"Shorthand for `fleet set {validators.GATEWAY_KEY}`.\n\n{setkey.__doc__}",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    set_parser = commands.add_parser(
        "set",
        help="Give one ~/.claude/settings.json key and its mirrors a new value on every machine",
        description=setkey.__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    set_parser.add_argument(
        "key", help="dotted key path, e.g. env.AWS_BEARER_TOKEN_BEDROCK; the value is read from stdin or a prompt"
    )
    args = parser.parse_args(argv)
    if args.command in ("key", "set") and args.apply:
        parser.error(f"`fleet {args.command}` always applies: drop --apply")
    try:
        if args.command == "key":
            return setkey.run(validators.GATEWAY_KEY, retry="fleet key")
        if args.command == "set":
            return setkey.run(args.key)
        return sync.sync(apply=args.apply)
    except (ToolMissing, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
