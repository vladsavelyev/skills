"""The agent side: read the local service's API and print it compactly."""

import json
import os
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any

BASE_URL = os.environ.get("RESMON_URL", "http://127.0.0.1:3790/resources")


class Unreachable(Exception):
    pass


def get(path: str) -> Any:
    url = f"{BASE_URL}/api/{path}"
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise Unreachable(f"{url} answered {exc.code}: {exc.read().decode(errors='replace')}") from exc
    except urllib.error.URLError as exc:
        raise Unreachable(
            f"no resmon service at {BASE_URL} ({exc.reason}). It runs only where `resmon install` was run;"
            " set RESMON_URL to reach another machine's"
        ) from exc


def gib(n: float) -> str:
    return f"{n / 2**30:.1f}G"


def render_headroom(room: dict[str, Any]) -> str:
    verdict = "ok: room for heavy work" if room["ok"] else "busy: " + "; ".join(room["reasons"])
    return (
        f"{verdict}\nfree: {room['free_cores']:.1f} cores, {gib(room['mem_available'])} RAM, {gib(room['swap_free'])} swap;"
        f" memory pressure {room['memory_pressure']:.1f}%"
    )


def _table(rows: list[list[str]]) -> str:
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join(
        "  ".join(c.rjust(w) if i < 4 else c for i, (c, w) in enumerate(zip(r, widths, strict=True))).rstrip()
        for r in rows
    )


def render_now(data: dict[str, Any]) -> str:
    s = data["system"]
    lines = [
        render_headroom(data["headroom"]),
        (
            f"machine: {s['cpu_busy']:.1f}/{s['ncpu']} cores busy, load {s['load1']:.1f};"
            f" RAM {gib(s['mem_used'])}/{gib(s['mem_total'])}; swap {gib(s['swap_used'])}/{gib(s['swap_total'])};"
            f" disk {gib(s['disk_used'])}/{gib(s['disk_total'])}"
        ),
        *(f"warning: {w}" for w in data["warnings"]),
        "",
        "by kind (memory = anonymous RAM + swap):",
        _table([["memory", "swap", "cores", "procs", "kind"]] + [
            [gib(k["memory"]), gib(k["swap"]), f"{k['cpu']:.2f}", str(k["nproc"]), k["kind"]] for k in data["by_kind"]
        ]),
        "",
        "by owner:",
        _table([["memory", "swap", "cores", "procs", "owner"]] + [
            [gib(o["memory"]), gib(o["swap"]), f"{o['cpu']:.2f}", str(o["nproc"]),
             f"{o['owner_type']}: {o['owner']}" + (f"  [{o['detail']}]" if o["detail"] else "")
             + "  (" + ", ".join(f"{k['kind']} {gib(k['memory'])}" for k in o["kinds"]) + ")"]
            for o in data["by_owner"]
        ]),
    ]  # fmt: skip
    return "\n".join(lines)


def render_procs(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "no process held >=256 MiB or >=0.5 cores in that window"
    table = [["peak mem", "peak swap", "peak cores", "pid", "seen", "owner / kind / command"]]
    for r in rows:
        seen = f"{datetime.fromtimestamp(r['first_seen']):%H:%M}-{datetime.fromtimestamp(r['last_seen']):%H:%M}"
        who = f"{r['owner_type']}: {r['owner']} / {r['kind']} / {r['command']}"
        table.append([gib(r["peak_memory"]), gib(r["peak_swap"]), f"{r['peak_cpu']:.2f}", str(r["pid"]), seen, who])
    return _table(table)
