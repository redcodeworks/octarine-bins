"""The weekly upstream report (bump_report.py): one rolling issue, never a pull request.

Real git (a clone with the real bump_report.py and ci.py next to the stub bump_run.py of
tests/fakes, which moves a pin on request: the decisions per pin are bump_run.py's own
business, see test_pins.py); the issue calls go through githubkit to the fake GitHub API.
"""

import os
import shutil
import subprocess
import sys

import pytest

from conftest import FAKES, find_script, git, github_api


@pytest.fixture
def run(tmp_path, github):
    """A function that runs bump_report.py in a fresh clone; `UPSTREAM_<PIN>` sets upstream."""
    clone = tmp_path / "clone"
    clone.mkdir()
    git(clone, "init", "-q", "-b", "testing")
    scripts = clone / ".github/scripts"
    (scripts / "00-lib").mkdir(parents=True)
    (scripts / "50-bump").mkdir()
    shutil.copy(find_script("bump_report.py"), scripts / "50-bump")
    shutil.copy(find_script("ci.py"), scripts / "00-lib")
    shutil.copy(FAKES / "bump_run.py", scripts / "50-bump")
    (clone / "pins.txt").write_text("scx=1\nextest=1\nghostty=1\nbuilder=1\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "init")

    def go(**env):
        """Run the report; returns the process (exit status not checked)."""
        return subprocess.run(
            [sys.executable, "-I", ".github/scripts/50-bump/bump_report.py"],
            cwd=clone,
            env={
                **os.environ,
                "BUMP_PINS": "scx extest ghostty builder",
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@t",
                **env,
            },
            capture_output=True,
            text=True,
        )

    return go


def test_an_outdated_pin_opens_one_issue_with_its_row_and_nothing_else(run, github):
    """Only the moved pin is in the table; no pull request is made."""
    done = run(UPSTREAM_SCX="2")
    assert done.returncode == 0, done.stderr
    assert [(kind, n) for kind, n, _ in github.issue_log] == [("create", 200)]
    body = github.issue_log[0][2]
    assert "| scx | 1 | 2 | upstream | 3 |" in body
    assert "extest" not in body
    assert github.created == []


def test_an_unchanged_rerun_writes_nothing_and_a_new_value_edits_in_place(run, github):
    """Same values: no write. Another value: an update of the same issue, never a second."""
    run(UPSTREAM_SCX="2")
    run(UPSTREAM_SCX="2")
    assert len(github.issue_log) == 1
    run(UPSTREAM_SCX="3", UPSTREAM_EXTEST="2")
    assert [(kind, n) for kind, n, _ in github.issue_log] == [
        ("create", 200),
        ("update", 200),
    ]
    assert len(github.issues) == 1
    assert "| extest | 1 | 2 | upstream | 3 |" in github.issues[0]["body"]


def test_everything_current_closes_the_issue_and_opens_none(run, github):
    """The issue goes when the last pin is current; with no issue, nothing is written."""
    assert run().returncode == 0
    assert github.issue_log == []
    run(UPSTREAM_SCX="2")
    run()
    assert github.issue_log[-1] == ("update", 200, "closed")
    assert github.issues == []


def test_a_failed_check_turns_the_run_red_and_keeps_the_issue(run, github):
    """A pin that cannot be checked proves nothing: the issue stays, the run fails."""
    run(UPSTREAM_SCX="2")
    done = run(UPSTREAM_SCX="fail")
    assert done.returncode == 1
    assert len(github.issues) == 1
    assert "closed" not in [entry[2] for entry in github.issue_log]


def test_the_dry_run_touches_no_issue(run, github):
    """DRY_RUN prints the report and makes no write."""
    assert run(UPSTREAM_SCX="2", DRY_RUN="1").returncode == 0
    assert github.issue_log == []


def test_an_issue_without_the_marker_is_not_ours(run, github):
    """A foreign open issue is never edited or closed."""
    github.issues.append(github_api.issue(7, "someone else's issue"))
    run()
    assert [entry[1] for entry in github.issue_log] == []
    run(UPSTREAM_SCX="2")
    assert [(kind, n) for kind, n, _ in github.issue_log] == [("create", 201)]
