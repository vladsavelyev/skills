import pytest

from ship import problems
from ship.legacy import github as old
from ship.legacy import importer
from ship.tests.factories import REPO


def _issue(state: str, labels: tuple[str, ...] = ("sev:low",)) -> old.Issue:
    closed = state != "OPEN"
    return old.Issue(
        number=12,
        title="P12",
        url="https://github.com/o/r/issues/12",
        state=state,
        state_reason="NOT_PLANNED" if closed else None,
        body="",
        created_at="2026-01-01T00:00:00Z",
        closed_at="2026-01-04T00:00:00Z" if closed else None,
        author="a",
        labels=labels,
        repo_id="R_o/r",
    )


_FIXED = old.Step("closed", "2026-01-02T00:00:00Z", "a", reason="COMPLETED")
_REOPENED = old.Step("reopened", "2026-01-03T00:00:00Z", "a")
_WONTFIX = old.Step("closed", "2026-01-04T00:00:00Z", "a", reason="NOT_PLANNED")


@pytest.mark.parametrize(
    ("issue", "steps"),
    [
        (_issue("OPEN"), [_FIXED, _REOPENED]),
        (_issue("CLOSED", ("sev:low", "wontfix")), [_FIXED, _REOPENED, _WONTFIX]),
    ],
)
def test_a_problem_whose_last_close_isnt_a_fix_keeps_its_fix_commits(issue, steps):
    imported = problems.Problem.of(importer._problem(issue, steps, ["abc"], lambda closed_as, at: closed_as), repo=REPO)
    assert imported.fix_commits == ("abc",)
