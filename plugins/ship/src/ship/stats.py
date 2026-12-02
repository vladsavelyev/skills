"""Review statistics: what every review round of a feature found, who found it, how each find closed,
and what came after the round, as one record per feature (`feature_record`).

The rounds and their credits live in each feature's state block, how each find closed lives on its
problem issue, and the PR's size and outcome on the PR. A record joins the three, so the questions
the stats are for (how big a PR should be, which reviewers to run and how many) can be asked of a
file instead of hundreds of issues. `report` reads these records.
"""

from collections.abc import Mapping

from . import gate, problems
from .state import found_in, redesigns

# How a find closed, beside `problems.closed_as`'s own reasons: still open, or a number no problem
# issue of the repo has any more (deleted or transferred), which the rounds table calls `unknown` too.
OPEN = "open"
UNKNOWN = "unknown"

# What came after a round. `review again` and `redesign` read the history; the last round's outcome
# reads the feature's status. A round whose feature is still in flight has no decision yet.
REVIEW_AGAIN = "review again"
REDESIGN = "redesign"
MERGE = "merge"
CLOSE = "close"
ESCALATE = "escalate"
PENDING = "pending"
_LAST = {"merged": MERGE, "abandoned": CLOSE, "needs-decision": ESCALATE}


def feature_record(
    *, repo: str, issue: int, title: str, state: dict, pr: dict | None, problem_issues: Mapping[int, dict]
) -> dict:
    """The stats record of feature `issue` of `repo`: its schema-2 `state`, its PR's facts (`github.pr_facts`,
    None while no PR is linked) and the repo's problems by number (`github.problem_issues`)."""
    history = state["review_history"]
    at = [i for i, e in enumerate(history) if "event" not in e]
    rounds = [history[i] for i in at]
    redesigned = {r["run"] for r in redesigns(state)}
    return {
        "repo": repo,
        "issue": issue,
        "title": title,
        "branch": state["branch"],
        "base": state["base"],
        "status": state["status"],
        "pr": None if pr is None else _pr(pr),
        "redesigns": [{"run": r["run"], "reason": r["reason"]} for r in redesigns(state)],
        "rounds": [
            _round(
                entry,
                problem_issues,
                earlier=found_in(history[: at[i]]),
                decision=_decision(i, rounds, redesigned, state["status"]),
            )
            for i, entry in enumerate(rounds)
        ],
    }


def _pr(pr: dict) -> dict:
    return {
        "number": pr["number"],
        "state": pr["state"],
        "additions": pr["additions"],
        "deletions": pr["deletions"],
        "changed_files": pr["changedFiles"],
        "created_at": pr["createdAt"],
        "merged_at": pr["mergedAt"],
        "closed_at": pr["closedAt"],
    }


def _decision(index: int, rounds: list[dict], redesigned: set[int], status: str) -> str:
    if rounds[index]["run"] in redesigned:
        return REDESIGN
    if index + 1 < len(rounds):
        return REVIEW_AGAIN
    return _LAST.get(status, PENDING)


def _round(entry: dict, problem_issues: Mapping[int, dict], *, earlier: set[int], decision: str) -> dict:
    """One round as the stats keep it. A round from before the schema-2 upgrade (`placeholder`) kept no detail, and
    one from before ship recorded its finds, credits or grade has None for each it lacks."""
    if entry.get("placeholder"):
        return {"run": entry["run"], "recorded": False, "decision": decision}
    reviewers = _reviewers(entry)
    found = entry.get("found")
    return {
        "run": entry["run"],
        "recorded": True,
        "sha": entry["sha"],
        "new_blocking": entry["new_blocking"],
        "new_low": entry["new_low"],
        "regressions": entry["regressions"],
        "grade": _grade(entry.get("grade")),
        "reviewers": reviewers,
        "finds": None if found is None else _finds(entry, found, reviewers, problem_issues, earlier=earlier),
        "decision": decision,
    }


def _grade(grade: dict | None) -> dict | None:
    """A grade from before the risk was split into its door and blast radius has neither: None for both."""
    if grade is None:
        return None
    return {
        "risk": grade["risk"],
        "complexity": grade["complexity"],
        "door": grade.get("door"),
        "blast_radius": grade.get("blast_radius"),
    }


def _reviewers(entry: dict) -> list[dict] | None:
    """The round's reviewers, each with the problems credited to it. A round from before the credits
    kept its two models under `models` (`assess._reviewers`), so its reviewers' `found` is None; one
    from before that names no reviewer."""
    if "reviewers" in entry:
        return [
            {"model": c["model"], "code_review": c["code_review"], "found": sorted(c["found"])}
            for c in entry["reviewers"]
        ]
    if "models" in entry:
        return [
            {"model": entry["models"]["reviewer"], "code_review": False, "found": None},
            {"model": entry["models"]["code_review"], "code_review": True, "found": None},
        ]
    return None


def _finds(
    entry: dict,
    found: dict[str, list[int]],
    reviewers: list[dict] | None,
    problem_issues: Mapping[int, dict],
    *,
    earlier: set[int],
) -> list[dict]:
    regressed = set(gate.regressed(entry, problems.serious(found), earlier=earlier))
    repeats = {int(n): r for n, r in entry.get("repeats", {}).items()}
    credited = None if reviewers is None or any(r["found"] is None for r in reviewers) else reviewers
    finds = []
    for sev, numbers in found.items():
        for n in numbers:
            sub = problem_issues.get(n)
            finds.append(
                {
                    "number": n,
                    "severity": sev,
                    "closed_as": UNKNOWN if sub is None else (problems.closed_as(sub) or OPEN),
                    "handed_off": sub is not None and problems.is_handed_off(sub),
                    "regressed": n in regressed,
                    "repeats": repeats.get(n),
                    "found_by": None if credited is None else [r["model"] for r in credited if n in r["found"]],
                }
            )
    return sorted(finds, key=lambda f: f["number"])
