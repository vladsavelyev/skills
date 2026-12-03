"""The outcomes a feature's state block records beside its rounds, each read and written by this module alone: an
escalation to a human (`feature escalate`), a split of a PR into others (`feature split`), and a bug that got past a
merged PR's review (`feature escaped`). Each names the PR it is about, which `feature pr` may move the feature's link
off, and is recorded once: a command retried after a failure finds its record (`recorded`) and only finishes what it
started."""

from collections.abc import Callable
from dataclasses import dataclass, fields
from typing import ClassVar

from . import problems


@dataclass(frozen=True)
class Escalation:
    KEY: ClassVar = "escalations"

    run: int
    pr: int | None
    reason: str
    problems: tuple[int, ...]
    at: str

    def same(self, other: "Escalation") -> bool:
        return (self.run, self.pr, self.reason, self.problems) == (other.run, other.pr, other.reason, other.problems)


@dataclass(frozen=True)
class Split:
    KEY: ClassVar = "splits"

    run: int
    pr: int
    into: tuple[int, ...]
    reason: str
    at: str

    @classmethod
    def of(cls, *, run: int, pr: int, into: list[int], reason: str, at: str) -> "Split":
        return cls(run, pr, tuple(sorted(set(into))), reason, at)

    def same(self, other: "Split") -> bool:
        return (self.run, self.pr, self.into) == (other.run, other.pr, other.into)

    @property
    def parts(self) -> str:
        return ", ".join(f"#{n}" for n in self.into)


@dataclass(frozen=True)
class Escape:
    KEY: ClassVar = "escapes"

    issue: int
    pr: int
    sev: str
    reason: str
    at: str

    def same(self, other: "Escape") -> bool:
        return (self.issue, self.pr, self.sev) == (other.issue, other.pr, other.sev)

    @property
    def serious(self) -> bool:
        return problems.is_serious(self.sev)


type Outcome = Escalation | Split | Escape


def _numbers(value: object) -> bool:
    return isinstance(value, list) and all(type(n) is int for n in value)


def _number_or_none(value: object) -> bool:
    return value is None or type(value) is int


def _a(kind: type) -> Callable[[object], bool]:
    return lambda value: type(value) is kind


_FIELDS: dict[type, dict[str, Callable[[object], bool]]] = {
    Escalation: {"run": _a(int), "pr": _number_or_none, "reason": _a(str), "problems": _numbers, "at": _a(str)},
    Split: {"run": _a(int), "pr": _a(int), "into": _numbers, "reason": _a(str), "at": _a(str)},
    Escape: {"issue": _a(int), "pr": _a(int), "sev": _a(str), "reason": _a(str), "at": _a(str)},
}


def read[T: Outcome](state: dict, kind: type[T]) -> tuple[T, ...]:
    """The `kind` outcomes `state` records, oldest first. A block without the key records none: kept ON PURPOSE, as
    blocks written before the outcomes were recorded are in the feature issues."""
    return tuple(_parse(kind, stored) for stored in state.get(kind.KEY, []))


def add(state: dict, outcome: Outcome) -> None:
    state[outcome.KEY] = [*state.get(outcome.KEY, []), _stored(outcome)]


def remove(state: dict, outcome: Outcome) -> None:
    state[outcome.KEY] = [s for s in state.get(outcome.KEY, []) if _parse(type(outcome), s) != outcome]


def recorded[T: Outcome](state: dict, outcome: T) -> T | None:
    """The outcome `state` records that `outcome` is the same as (`same`), or None: a command that finds one is a retry
    of the one that recorded it."""
    return next((r for r in read(state, type(outcome)) if r.same(outcome)), None)


def escape_of(state: dict, issue: int) -> Escape | None:
    return next((e for e in read(state, Escape) if e.issue == issue), None)


def _stored(outcome: Outcome) -> dict:
    return {f.name: list(v) if isinstance(v := getattr(outcome, f.name), tuple) else v for f in fields(outcome)}


def _parse[T: Outcome](kind: type[T], stored: object) -> T:
    checks = _FIELDS[kind]
    if not isinstance(stored, dict) or stored.keys() != checks.keys():
        raise ValueError(f"A recorded {kind.__name__.lower()} is not one: {stored!r}")
    if wrong := [name for name, ok in checks.items() if not ok(stored[name])]:
        raise ValueError(f"A recorded {kind.__name__.lower()}'s {', '.join(wrong)} can't be read: {stored!r}")
    return kind(**{name: tuple(v) if isinstance(v, list) else v for name, v in stored.items()})
