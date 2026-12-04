"""`resmon install`: run `resmon serve` as a systemd system service, started at boot, as the current user.

It runs from the vlad-skills marketplace clone, which the `sync` plugin keeps on origin/main; the service
restarts onto new code at `resmon install` (idempotent) or `sudo systemctl restart resmon`.
"""

import getpass
import shutil
import subprocess
from pathlib import Path

UNIT_PATH = Path("/etc/systemd/system/resmon.service")
MARKETPLACE_PLUGIN = Path.home() / ".claude/plugins/marketplaces/vlad-skills/plugins/resmon"

UNIT = """\
[Unit]
Description=resmon: per-process resource tracker (dashboard and API at http://{host}:{port}/resources/)
After=network-online.target docker.service

[Service]
User={user}
Environment=HOME={home}
Environment=PATH={uv_dir}:/usr/local/bin:/usr/bin:/bin
ExecStart={plugin}/bin/resmon serve --host {host} --port {port} --interval {interval:g} --retention-days {retention:g} --db /var/lib/resmon/resmon.sqlite{t3}
StateDirectory=resmon
Restart=on-failure
RestartSec=10
# The monitor must not become what it monitors: low priority, and a hard memory cap (it uses ~40 MB).
Nice=10
IOSchedulingClass=idle
MemoryMax=512M

[Install]
WantedBy=multi-user.target
"""


def unit_text(plugin: Path, host: str, port: int, interval: float, retention_days: float, t3_db: Path | None) -> str:
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv is not on PATH; the service runs resmon with it")
    return UNIT.format(
        user=getpass.getuser(),
        home=Path.home(),
        uv_dir=Path(uv).parent,
        plugin=plugin,
        host=host,
        port=port,
        interval=interval,
        retention=retention_days,
        t3=f" --t3-db {t3_db}" if t3_db else "",
    )


def install(plugin: Path, host: str, port: int, interval: float, retention_days: float, t3_db: Path | None) -> int:
    if not (plugin / "bin/resmon").is_file():
        raise RuntimeError(f"{plugin}/bin/resmon does not exist: pass --plugin-dir with the plugin's checkout")
    text = unit_text(plugin, host, port, interval, retention_days, t3_db)
    subprocess.run(["sudo", "tee", str(UNIT_PATH)], input=text.encode(), stdout=subprocess.DEVNULL, check=True)
    subprocess.run(["sudo", "systemctl", "daemon-reload"], check=True)
    subprocess.run(["sudo", "systemctl", "enable", "resmon.service"], check=True)
    subprocess.run(["sudo", "systemctl", "restart", "resmon.service"], check=True)
    print(f"resmon: installed {UNIT_PATH}, running from {plugin}; dashboard at http://{host}:{port}/resources/")
    return 0
