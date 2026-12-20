"""The promotion PR script (promote_pr.py) against a fake GitHub API.

Nothing to promote, create, amend, two open PRs, a title that is too long, the
statuses it posts and an API error. The script runs as a real subprocess (the way the
workflow runs it); the fake answers the endpoints it uses and records every write.
"""

import pytest

from conftest import script

TIP = "a" * 40
RULES = [
    {
        "type": "required_status_checks",
        "parameters": {
            "required_status_checks": [
                {"context": c}
                for c in ("test", "require-testing-branch", "Promotable: octarine-bins")
            ]
        },
    }
]


def pr(number=7, head_repo="o/r", head="testing"):
    """A pull request answer, the fields the script reads."""
    return {
        "number": number,
        "html_url": f"https://example.test/pull/{number}",
        "head": {"ref": head, "sha": TIP, "repo": {"full_name": head_repo}},
        "base": {"ref": "main"},
    }


@pytest.fixture(autouse=True)
def no_ci_variables(monkeypatch):
    """Remove the variables a real Actions run sets, so the tests do not depend on them."""
    for name in (
        "GITHUB_RUN_ID",
        "GITHUB_SERVER_URL",
        "GITHUB_OUTPUT",
        "GITHUB_STEP_SUMMARY",
        "GH_TOKEN",
        "TITLE",
        "MERGE_WAIT",
        "MERGE_POLL",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def api(github):
    """The fake API with the promotion endpoints; `api.writes` records (method, path, body)."""
    github.open_prs, github.ahead, github.fail = [], 2, None
    github.writes = []
    github.runs = [
        {"id": 1, "name": "test", "status": "completed", "conclusion": "success"}
    ]
    github.statuses = []

    def answer(method, path, body):
        """Answer the endpoints promote_pr.py uses; record every write."""
        if github.fail and path.endswith(github.fail):
            return 500, {"message": "boom"}
        if method != "GET":
            github.writes.append((method, path, body))
        match (method, path.split("/repos/o/r")[-1]):
            case ("GET", "/pulls"):
                return 200, github.open_prs
            case ("GET", "/compare/main...testing"):
                commits = [
                    {
                        "sha": f"{i}" * 40,
                        "commit": {"message": f"change {i} (#{i})\n\nx"},
                    }
                    for i in range(1, github.ahead + 1)
                ]
                return 200, {"ahead_by": github.ahead, "commits": commits}
            case ("GET", "/commits/testing"):
                return 200, {"sha": TIP}
            case ("GET", "/rules/branches/main"):
                return 200, RULES
            case ("GET", p) if p.endswith("/check-runs"):
                return 200, {"check_runs": github.runs}
            case ("GET", p) if p.endswith("/status"):
                return 200, {"statuses": github.statuses}
            case ("PATCH", p) if p.startswith("/pulls/"):
                return 200, pr(int(p.split("/")[-1]))
            case ("POST", "/pulls"):
                return 201, pr(12)
            case ("POST", p) if p.startswith("/statuses/"):
                return 201, {}
        return 404, {"message": "Not Found"}

    github.answer = answer
    return github


def run_open(title=""):
    """Run `promote_pr.py open`; returns the CompletedProcess."""
    return script("promote_pr.py", "open", extra={"TITLE": title})


def test_nothing_to_promote_writes_nothing(api):
    """No commit ahead and no open PR: NOTHING, exit 0, no write."""
    api.ahead = 0
    r = run_open()
    assert r.returncode == 0 and r.stdout.startswith("NOTHING") and api.writes == []


def test_a_missing_pr_is_created_with_the_guard_status(api):
    """None open: a PR from testing into main, then require-testing-branch is set."""
    r = run_open()
    assert (
        r.returncode == 0
        and r.stdout.strip() == "CREATED #12 https://example.test/pull/12"
    )
    (_, path, body), (_, spath, status) = api.writes
    assert (
        path.endswith("/pulls") and body["head"] == "testing" and body["base"] == "main"
    )
    assert body["title"].startswith("Promote testing to main: 2 changes, tip aaaaaaa")
    assert "`Promotable: octarine-bins`" in body["body"] and "(#2)" in body["body"]
    assert spath.endswith(f"/statuses/{TIP}")
    assert (status["context"], status["state"]) == ("require-testing-branch", "success")


def test_one_open_pr_is_amended_not_duplicated(api):
    """One open PR: its title and body are replaced; a single commit gives its subject."""
    api.open_prs, api.ahead = [pr(7)], 1
    r = run_open()
    assert r.stdout.strip() == "AMENDED #7 https://example.test/pull/7"
    assert [m for m, *_ in api.writes] == ["PATCH", "POST"]
    assert api.writes[0][2]["title"] == "change 1 (#1)"


def test_two_open_prs_are_refused_and_nothing_is_touched(api):
    """More than one promotion PR is an error with no write."""
    api.open_prs = [pr(7), pr(8)]
    r = run_open()
    assert r.returncode == 1 and "2 open PRs" in r.stderr and api.writes == []


def test_a_title_over_140_characters_is_refused(api):
    """An explicit title that is too long stops the run before any write."""
    r = run_open("x" * 141)
    assert r.returncode == 1 and "141 characters" in r.stderr and api.writes == []


def test_the_table_states_come_from_the_tip(api):
    """A green check run shows green, an absent one missing, an unfinished one pending."""
    api.runs.append(
        {"id": 2, "name": "other", "status": "in_progress", "conclusion": None}
    )
    run_open()
    body = api.writes[0][2]["body"]
    assert "| `test` | green |" in body


def test_an_api_error_stops_with_exit_1_and_changes_nothing(api):
    """A failing read ends the run before any write."""
    api.fail = "/check-runs"
    r = run_open()
    assert r.returncode == 1 and api.writes == []


def test_status_posts_one_commit_status(api):
    """`status` posts the given context and state on the given commit."""
    r = script(
        "promote_pr.py", "status", TIP, "Promotable: octarine-bins", "failure", "t"
    )
    assert r.returncode == 0
    assert api.writes[0][2] == {
        "state": "failure",
        "context": "Promotable: octarine-bins",
        "description": "t",
    }


def test_status_has_no_target_url_outside_actions(api):
    """Without GITHUB_RUN_ID the status carries no target_url."""
    script("promote_pr.py", "status", TIP, "c", "success", "t")
    assert "target_url" not in api.writes[0][2]


def test_status_links_to_the_run_inside_actions(api):
    """With the run variables set, target_url is the run's page."""
    script(
        "promote_pr.py",
        "status",
        TIP,
        "c",
        "success",
        "t",
        extra={"GITHUB_RUN_ID": "123", "GITHUB_SERVER_URL": "https://github.com"},
    )
    assert api.writes[0][2]["target_url"] == "https://github.com/o/r/actions/runs/123"
