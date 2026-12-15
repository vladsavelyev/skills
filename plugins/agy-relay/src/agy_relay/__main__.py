"""agy-relay: let Antigravity (agy) reach Gemini through a Vertex AI express endpoint.

agy-relay serve --upstream URL     relay on 127.0.0.1 (what the service runs)
agy-relay install --upstream URL   install and start that service
"""

import argparse
import sys
from pathlib import Path

from . import install, relay

DEFAULT_PORT = 3794


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="agy-relay", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    for name in ("serve", "install"):
        sub = commands.add_parser(name, help="run the relay" if name == "serve" else "install the relay as a service")
        sub.add_argument("--upstream", required=True, help="the express endpoint's base URL, before /v1/publishers")
        sub.add_argument("--port", type=int, default=DEFAULT_PORT, help="port on 127.0.0.1 to listen on")
        if name == "install":
            sub.add_argument("--plugin-dir", type=Path, default=install.MARKETPLACE_PLUGIN, help="checkout to run from")

    args = parser.parse_args()
    match args.command:
        case "serve":
            relay.serve(args.upstream, args.port)
            return 0
        case "install":
            return install.install(args.plugin_dir, args.upstream, args.port)
    return 2


if __name__ == "__main__":
    sys.exit(main())
