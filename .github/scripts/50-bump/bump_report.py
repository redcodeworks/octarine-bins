#!/usr/bin/env python3
"""The weekly upstream report: which pins are outdated, as a job summary and ONE issue.

Usage: bump_report.py
(env GITHUB_TOKEN, GITHUB_REPOSITORY, GITHUB_API_URL; DRY_RUN=1; BUMP_PINS required:
the pin(s) to check, space separated; BUMP_BASE, REPO_ROOT for the tests)

Every pin is checked by bump_run.py on a throwaway commit of the checkout (the same
decision that makes a bump commit; nothing is pushed, no branch or pull request is made).
A pin that has a newer upstream value is OUTDATED. The result goes into the job summary
and into ONE rolling issue of this repository, found by a marker line in its body:
  - something is outdated and there is no issue: it is created;
  - something is outdated and the issue exists: its body is replaced when it changed
    (an unchanged rerun writes nothing), it stays the only issue;
  - everything is current and the issue exists: it is closed with a comment;
  - a pin check FAILED: the run turns red and an existing issue is left alone unless
    something else is outdated (a failed check says nothing about the failed pin).
DRY_RUN=1 prints the body and touches nothing.
"""

import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "00-lib"))
import ci  # noqa: E402

TITLE = "Upstream updates available"
LABEL = "dependencies"
MARKER = "<!-- octarine-bins: upstream report, edited in place by bump-pins.yml -->"

# bump_run.py's status line for a fork that lags a newer upstream release: outdated, but
# there is no commit to read the row from
FORK_BEHIND = "the fork is behind upstream"

HOW_TO_BUMP = """How to bump (by hand, nothing opens a pull request for these pins by itself):
`gh workflow run bump-pins.yml --ref testing -f bump_components=true` opens one pull request per outdated pin, or run `BUMP_PINS=<pin> python -I .github/scripts/50-bump/bump_weekly.py` from a clone (see CLAUDE.md, "Pin policy")."""


def git(*args):
    """Run git with `args`; returns the CompletedProcess (text output), never raises."""
    return subprocess.run(["git", *args], capture_output=True, text=True)


def summary(line):
    """Log `line` and append it to the job summary."""
    ci.log.info(line)
    ci.append_to("GITHUB_STEP_SUMMARY", line)


def check_pin(pin, start):
    """Check ONE pin from the commit `start`; returns (state, fields).

    The state is `outdated` (fields: the table row `pin | from | to | what | days` as a
    list, or `[pin, "", "", status, ""]` for a lagging fork), `current` (fields: the
    status line as a one-item list) or `failed`. bump_run.py is the decision: a bump
    commit means a newer value, its status line (stdout) says everything else.
    """
    # every pin starts from the same commit, whatever the previous pin left behind
    git("checkout", "-q", "--detach", start)
    done = subprocess.run(
        [sys.executable, "-I", str(HERE / "bump_run.py"), pin],
        capture_output=True,
        text=True,
    )
    sys.stderr.write(done.stderr)

    # a failing check (an error annotation went to stderr already)
    if done.returncode != 0:
        return "failed", [pin]
    status = done.stdout.strip()

    # a new commit holds the row of the table in its message body
    if git("rev-list", f"{start}..HEAD").stdout.strip():
        body = git("log", "-1", "--format=%b", "HEAD").stdout.splitlines() or [""]
        return "outdated", [f.strip() for f in body[0].split(" | ")]

    # no commit: a lagging fork still means upstream has something newer
    if FORK_BEHIND in status:
        return "outdated", [pin, "", "", status, ""]
    return "current", [status or f"{pin}: nothing to bump"]


def render(outdated, failed):
    """The issue body (markdown) for the outdated rows and the failed pins."""
    lines = [
        MARKER,
        "",
        "Upstream has newer values than the pins of this repository (checked weekly by `bump-pins.yml`; this issue is edited in place and closed when everything is current):",
        "",
        "| pin | now | upstream | what changed | days the new value has existed |",
        "|---|---|---|---|---|",
        *(
            "| " + " | ".join((f + [""] * 5)[:5]) + " |"
            for f in outdated
        ),
        "",
    ]

    # a failed check is named, so the table is not mistaken for a complete one
    if failed:
        lines += [f"Not checked (the check failed): {', '.join(failed)}.", ""]
    lines.append(HOW_TO_BUMP)
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    run = os.environ.get("GITHUB_RUN_ID")

    # a link to the run that wrote this, when there is one
    if run:
        lines += ["", f"Last updated by {server}/{os.environ['GITHUB_REPOSITORY']}/actions/runs/{run}"]
    return "\n".join(lines)


def find_issue(gh, parts):
    """The oldest open issue of this repository whose body carries MARKER, or None."""
    issues = gh.rest.paginate(gh.rest.issues.list_for_repo, state="open", **parts)

    # the issues endpoint lists pull requests too; ours is an issue with the marker
    ours = [i for i in issues if not i.pull_request and MARKER in (i.body or "")]
    return min(ours, key=lambda i: i.number, default=None)


def sync_issue(outdated, failed):
    """Create, update or close the one rolling issue; returns a one-line account."""
    gh = ci.github()
    owner, name = os.environ["GITHUB_REPOSITORY"].split("/")
    parts = {"owner": owner, "repo": name}
    issue = find_issue(gh, parts)

    # something is outdated: the issue holds the table
    if outdated:
        body = render(outdated, failed)

        # no issue yet
        if not issue:
            made = gh.rest.issues.create(
                data={"title": TITLE, "body": body, "labels": [LABEL]}, **parts
            )
            return f"opened {made.parsed_data.html_url}"

        # the same text again (apart from the run link) writes nothing
        if issue.body.split("\n\nLast updated by")[0] == body.split("\n\nLast updated by")[0]:
            return f"#{issue.number} is up to date"
        gh.rest.issues.update(
            issue_number=issue.number, data={"title": TITLE, "body": body}, **parts
        )
        return f"updated #{issue.number}"

    # nothing outdated, but a check failed: say nothing about the issue
    if failed:
        return "left the issue alone (a check failed)"

    # everything is current: close the issue
    if issue:
        gh.rest.issues.create_comment(
            issue_number=issue.number,
            data={"body": "Everything is current again; closing."},
            **parts,
        )
        gh.rest.issues.update(
            issue_number=issue.number, data={"state": "closed"}, **parts
        )
        return f"closed #{issue.number}"
    return "everything is current; no issue"


def main(argv=None):
    """Report on every pin named in BUMP_PINS; returns 1 when a check failed.

    Reads BUMP_PINS (required), DRY_RUN and REPO_ROOT from the environment. The checks
    happen on commits of this checkout, which is put back on its starting commit.
    """
    ci.arg_parser(__doc__).parse_args(argv)
    os.chdir(os.environ.get("REPO_ROOT") or HERE.parents[2])
    pins = os.environ.get("BUMP_PINS", "").split()

    # nothing to check means a misconfigured caller: say so
    if not pins:
        ci.log.error("BUMP_PINS is empty: name the pin(s) to check")
        return 1
    start = git("rev-parse", "HEAD").stdout.strip()
    summary("## Upstream report")
    outdated, failed = [], []
    for pin in pins:
        state, fields = check_pin(pin, start)
        if state == "outdated":
            outdated.append(fields)
            summary(f"- `{pin}`: outdated, {fields[1]} to {fields[2]} {fields[3]}")
        elif state == "failed":
            failed.append(pin)
            summary(f"- `{pin}`: the check FAILED")
        else:
            summary(f"- `{pin}`: current ({fields[0]})")
    git("checkout", "-q", "--detach", start)

    # the dry run shows the body and writes nothing
    if os.environ.get("DRY_RUN"):
        summary("Dry run: no issue is touched. The body would be:")
        summary(render(outdated, failed) if outdated else "(no issue: nothing is outdated)")
    else:
        summary(f"Issue: {sync_issue(outdated, failed)}")
    return 1 if failed else 0


# run only as a script, not when a test imports the module
if __name__ == "__main__":
    sys.exit(main())
