"""`fleet set <key>` / `fleet key`: give one `~/.claude/settings.json` key and its mirrors a new value on every machine.

The value comes from stdin, or a prompt that doesn't echo it, and is never printed: the report shows
key names and a sha256 prefix only. It's validated first when the key has a validator (VALIDATORS),
written here with a `.bak-<timestamp>` copy of the old file, pushed to the hosts through the
settings sync with only that key selected, and read back from every machine to compare hashes. The
key's mirrors (copies elsewhere, e.g. Codex's config or a T3 Code provider's secret: mirrors.py) get the
value on every machine too, and are checked the same way.
"""

import getpass
import hashlib
import json
import sys
from collections.abc import Callable
from functools import partial

from . import mirrors, validators
from .machine import Machine
from .mirrors import FileMirror, Mirror, T3Mirror
from .sync import (
    SETTINGS_JSON,
    Config,
    Report,
    flatten,
    is_machine_key,
    kept,
    load_config,
    parse_settings,
    settings_json,
    sync_settings_file,
)


def run(key: str, *, retry: str | None = None) -> int:
    """The CLI: refuse a bad key before asking for its value."""
    config = load_config()
    check_key(key, config)
    value = read_value(key)
    machines = [Machine(None), *(Machine(h) for h in config.hosts)]
    return set_key(machines, key, value, [m for m in config.mirrors if m.setting == key], retry=retry)


def check_key(key: str, config: Config) -> None:
    top, dot, sub = key.partition(".")
    if not top or (dot and not sub):
        raise RuntimeError(f"`{key}` is not a settings key path: give `name` or `object.name`, e.g. `env.MY_TOKEN`")
    if is_machine_key(key, config.machine_settings):
        raise RuntimeError(f"`{key}` is each machine's own (machine_settings in the fleet config): set it on each one")


def read_value(key: str) -> str:
    """From stdin when it isn't a terminal (`fleet set KEY < file`), else from a prompt that doesn't echo."""
    if sys.stdin.isatty():
        value = getpass.getpass(f"New value for {key} (not echoed): ")
    else:
        value = sys.stdin.read().removesuffix("\n").removesuffix("\r")
    if not value:
        raise RuntimeError(f"no value given for {key}")
    return value


def with_value(settings: dict, key: str, value: str) -> dict:
    """A copy of `settings` with `key` (a flattened name, as `fleet` syncs them) set to `value`."""
    new = json.loads(json.dumps(settings))
    top, dot, sub = key.partition(".")
    name = sub if dot else top
    match new.setdefault(top, {}) if dot else new:
        case dict() as parent if isinstance(parent.get(name, ""), str):
            parent[name] = value
            return new
        case dict() as parent:
            what = type(parent[name]).__name__
            raise RuntimeError(
                f"`{key}` in ~/{SETTINGS_JSON} is of type {what}, not a string: `fleet set` only replaces strings"
            )
        case _:
            raise RuntimeError(f"`{top}` in ~/{SETTINGS_JSON} is not an object, so it has no `{sub}`")


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:12]


def read_settings(machine: Machine) -> dict:
    text = machine.read(SETTINGS_JSON)
    if text is None:
        raise RuntimeError(f"{machine.name} has no ~/{SETTINGS_JSON}")
    return parse_settings(text, f"{machine.name}: ~/{SETTINGS_JSON}")


def set_mirror(machine: Machine, mirror: Mirror, value: str, report: Report) -> None:
    match mirror:
        case FileMirror():
            set_file_mirror(machine, mirror, value, report)
        case T3Mirror():
            set_t3_mirror(machine, mirror, value, report)


def set_file_mirror(machine: Machine, mirror: FileMirror, value: str, report: Report) -> None:
    text = machine.read(mirror.file)
    if text is None:
        report.note(f"{machine.name}: no ~/{mirror.file}, so no {mirror.key} to update")
        return
    new = mirror.with_value(text, value, f"{machine.name}: ~/{mirror.file}")
    if new == text:
        report.ok(f"{machine.name}: {mirror} identical")
        return
    backup = machine.write(mirror.file, new)
    report.fixed(f"{machine.name}: set {mirror}{kept(backup)}")


def t3_configured(machine: Machine, mirror: T3Mirror, report: Report) -> bool:
    """Whether this machine's T3 has the mirror's variable; a machine without it is skipped with a note."""
    text = machine.read(mirrors.T3_SETTINGS)
    if text is None:
        report.note(f"{machine.name}: no T3 Code settings, so no {mirror} to update")
        return False
    if not mirror.configured(text, f"{machine.name}: ~/{mirrors.T3_SETTINGS}"):
        report.note(f"{machine.name}: T3 Code has no {mirror} to update")
        return False
    return True


def set_t3_mirror(machine: Machine, mirror: T3Mirror, value: str, report: Report) -> None:
    if not t3_configured(machine, mirror, report):
        return
    old = machine.read(mirror.secret)
    if old is None:
        raise RuntimeError(
            f"{machine.name}: T3's settings keep {mirror} in its secret store, but ~/{mirror.secret} "
            "is not there: T3 may have moved its secrets, so `fleet` can't update it"
        )
    if old == value:
        report.ok(f"{machine.name}: {mirror} identical")
        return
    backup = machine.write(mirror.secret, value)
    # Replacing the settings file, unchanged, makes the T3 server reload it and restart the provider.
    machine.run(["sh", "-c", 'cp -p "$1" "$1.fleet-new" && mv -f "$1.fleet-new" "$1"', "sh", mirrors.T3_SETTINGS])
    report.fixed(f"{machine.name}: set {mirror}{kept(backup)}")


class Rollout:
    """One value going to every machine: what failed where, and the hash it's checked by."""

    def __init__(self, value: str):
        self.value = value
        self.want = fingerprint(value)
        self.report = Report()
        self.failed: set[str] = set()

    def fail(self, machine: Machine, text: str) -> None:
        self.failed.add(machine.name)
        # A Machine's own errors already start with its name.
        self.report.failed(f"{machine.name}: {text.removeprefix(f'{machine.name}: ')}")

    def attempt(self, machine: Machine, step: Callable[[], None]) -> None:
        """Run one machine's step; a failure is that machine's, and the others still get theirs."""
        try:
            step()
        except (RuntimeError, ValueError) as exc:
            self.fail(machine, str(exc))

    def check(self, machine: Machine, label: str, there: object) -> None:
        if there == self.value:
            self.report.ok(f"{machine.name}: {label}")
        elif there is None:
            self.fail(machine, f"has no {label}")
        else:
            got = fingerprint(there) if isinstance(there, str) else type(there).__name__
            self.fail(machine, f"{label} has sha256 {got}…, not {self.want}…")

    def verify(self, machine: Machine, key: str, copies: list[Mirror]) -> None:
        self.check(machine, key, flatten(read_settings(machine)).get(key))
        for mirror in copies:
            match mirror:
                case FileMirror():
                    text = machine.read(mirror.file)
                    if text is None:
                        self.report.note(f"{machine.name}: no ~/{mirror.file}")
                    else:
                        self.check(machine, str(mirror), mirror.value_in(text))
                case T3Mirror():
                    if t3_configured(machine, mirror, self.report):
                        self.check(machine, str(mirror), machine.read(mirror.secret))


def set_key(machines: list[Machine], key: str, value: str, copies: list[Mirror], *, retry: str | None = None) -> int:
    """`machines[0]` is this machine, the source; the rest are the hosts. `copies` are the key's mirrors."""
    here = machines[0]
    rollout = Rollout(value)
    report = rollout.report
    settings = read_settings(here)
    updated = with_value(settings, key, value)

    report.section(f"Validate {key}")
    validator = validators.VALIDATORS.get(key)
    if validator is None:
        report.note(f"no validator for {key}: it is written without being validated")
    else:
        validator(value, settings)
        report.ok(f"{key}: accepted by {validator.__name__}")
        # Validating takes a while: build on the file as it is now, not as it was before.
        settings = read_settings(here)
        updated = with_value(settings, key, value)

    report.section(f"Write {key}" + "".join(f", {m}" for m in copies))
    if updated == settings:
        report.ok(f"{here.name}: {key} already set to this value")
    else:
        backup = here.write(SETTINGS_JSON, settings_json(updated))
        report.fixed(f"{here.name}: set {key}{kept(backup)}")
    for machine in machines:
        if machine is not here:
            rollout.attempt(
                machine,
                partial(sync_settings_file, machine, SETTINGS_JSON, updated, lambda k: k == key, key, True, report),
            )
        for mirror in copies:
            rollout.attempt(machine, partial(set_mirror, machine, mirror, value, report))

    report.section(f"Verify: sha256 {rollout.want}… on every machine")
    for machine in machines:
        rollout.attempt(machine, partial(rollout.verify, machine, key, copies))

    print()
    if rollout.failed:
        again = retry or f"fleet set {key}"
        print(f"Failed on {', '.join(sorted(rollout.failed))}: run `{again}` again once fixed")
        return 1
    print(f"{key} is set on every machine.")
    return 0
