"""resmon: what is using this machine's CPU, memory and swap, by kind of process and by owner.

resmon now [--json]      usage this moment, by kind and by owner (T3 agent thread, container, service)
resmon headroom          exit 0 if there's room to start heavy work, 1 if the machine is busy (and why)
resmon procs [--hours H] processes that were big recently, with their peaks
resmon serve             the sampler, dashboard and API (what the systemd service runs)
resmon install           install and start that service
"""

import argparse
import json
import sys
from pathlib import Path

from . import client, install, service

DEFAULT_PORT = 3790
DEFAULT_T3_DB = Path.home() / ".t3/userdata/statev2.sqlite"


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="resmon", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    now = commands.add_parser("now", help="usage this moment, by kind and by owner")
    now.add_argument("--json", action="store_true", help="the API's full JSON, every process included")
    commands.add_parser("headroom", help="exit 0 if there's room for heavy work, 1 if busy")
    procs = commands.add_parser("procs", help="processes that were big (>=256 MiB or >=0.5 cores) recently")
    procs.add_argument("--hours", type=float, default=1.0)

    for name in ("serve", "install"):
        sub = commands.add_parser(name, help="run the service" if name == "serve" else "install the systemd service")
        sub.add_argument("--host", default="127.0.0.1", help="address to listen on (default: localhost only)")
        sub.add_argument("--port", type=int, default=DEFAULT_PORT)
        sub.add_argument("--interval", type=float, default=15.0, help="seconds between samples")
        sub.add_argument("--retention-days", type=float, default=7.0, help="history kept, in days")
        sub.add_argument(
            "--t3-db",
            type=Path,
            default=DEFAULT_T3_DB if DEFAULT_T3_DB.exists() else None,
            help="T3's statev2.sqlite, to name agents by thread title (default: ~/.t3/userdata/statev2.sqlite if present)",
        )
        if name == "serve":
            sub.add_argument("--db", type=Path, required=True, help="the SQLite file to keep history in")
        else:
            sub.add_argument("--plugin-dir", type=Path, default=install.MARKETPLACE_PLUGIN, help="checkout to run from")

    args = parser.parse_args()
    try:
        match args.command:
            case "now":
                data = client.get("now")
                print(json.dumps(data, indent=2) if args.json else client.render_now(data))
                return 0
            case "headroom":
                room = client.get("headroom")
                print(client.render_headroom(room))
                return 0 if room["ok"] else 1
            case "procs":
                print(client.render_procs(client.get(f"procs?hours={args.hours:g}")))
                return 0
            case "serve":
                cfg = service.Config(args.host, args.port, args.db, args.interval, args.retention_days, args.t3_db)
                return service.serve(cfg)
            case "install":
                return install.install(
                    args.plugin_dir, args.host, args.port, args.interval, args.retention_days, args.t3_db
                )
    except client.Unreachable as exc:
        print(f"resmon: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print(f"resmon: {exc}", file=sys.stderr)
        return 1
    raise AssertionError(f"unhandled command {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
