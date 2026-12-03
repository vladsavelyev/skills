"""Stop hook: a session holding a feature (`hold.py`) can't end its turn until the gate settles.

Claude Code runs it whenever the agent is about to end its turn. For each branch this session holds,
it first looks for a round of the branch among the session's in-flight background tasks, which the
hook's input lists. If one runs, the turn may end: the round's completion wakes the session, and the
first round tracks the branch as it runs, so nothing is judged yet. Otherwise it judges the gate.
OPEN or MERGED: the run is over, and the hold goes. Anything else: it blocks the stop, and Claude
Code hands the reason back to the agent, which goes on with what the gate asks for: fix the open
problems, review again, or leave on the record (`feature escalate`, `feature release`).
"""

import json
import os
import sys

from . import account, feature, hold, problems
from .placement import Run


def _why(run: Run, issue: int, state: dict, blocking: list[dict], decision) -> str:
    # Short: it lands in the agent's context each time the hook fires. The gate and its reasons, the
    # open problems, and the way back to the run: the ship skill's loop says what each gate asks for.
    listed = "\n".join(f"  #{s['number']} [{problems.severity(s)}] {s['title']}" for s in blocking) or "  none"
    return (
        f"ship: this session is shipping `{run.branch}` of {run.repo} (PR #{state['pr']}, feature #{issue}), no "
        f"round of it is running, and its gate is {decision}. Don't end the turn here.\n"
        f"Open problems:\n{listed}\n"
        f"{hold.work(run)}"
    )


def _dropped_gone(session: str) -> list[str]:
    return [f"ship: stopped holding `{g.branch}`: its checkout {g.checkout} is gone." for g in hold.drop_gone(session)]


def main() -> None:
    payload = json.load(sys.stdin)
    session = payload["session_id"]
    gone = _dropped_gone(session)
    blocks: list[str] = []
    failed: list[str] = []
    own_token = "GH_TOKEN" in os.environ
    for held in hold.held(session):
        branch, checkout = held.run.branch, held.checkout
        if "background_tasks" not in payload:
            failed.append(
                f"ship can't tell whether a round of `{branch}`, which this session holds, runs: this Claude Code's "
                "Stop hook input has no `background_tasks`, so the hold can't be enforced. Update Claude Code "
                "(`claude update`; 2.1.332 sends it)."
            )
            continue
        if held.round_running(payload["background_tasks"]):
            continue
        try:
            os.chdir(checkout)
        except FileNotFoundError:  # removed since the holds were read, as its close-out's tidy does
            gone += _dropped_gone(session)
            continue
        if not own_token:
            # Holds may be in repos of different accounts; each picks its own (`use_origin`).
            os.environ.pop("GH_TOKEN", None)
        if held.untracked():
            hold.release(session, held.run)
            gone.append(f"ship: stopped holding `{branch}`: it isn't a tracked feature in {checkout}.")
            continue
        try:
            account.use_origin()
            issue, state, blocking, decision = feature.gate_for(branch)
        except Exception as exc:  # one hold that can't be judged must not keep the others from being checked
            failed.append(f"ship couldn't judge the gate of `{branch}`, which this session holds: {exc}")
            continue
        if decision.settled:
            hold.release(session, held.run)
            continue
        blocks.append(_why(held.run, issue, state, blocking, decision))
    # A gate that can't be judged (GitHub down, or no list of the session's tasks) holds the stop once,
    # so the agent retries; the next stop in a row goes through, with the error shown, so an outage
    # can't trap the session. The hold stays: once the gate can be judged again, it holds as before.
    if failed and not payload.get("stop_hook_active"):
        blocks += [
            f"{why}\nRetry what you were doing; if the gate still can't be judged, say so and end the turn."
            for why in failed
        ]
    else:
        gone += failed
    out: dict = {}
    if blocks:
        out |= {"decision": "block", "reason": "\n\n".join(blocks)}
    if gone:
        out["systemMessage"] = "\n".join(gone)
    if out:
        print(json.dumps(out))


if __name__ == "__main__":
    main()
