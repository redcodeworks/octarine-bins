#!/usr/bin/env python3
"""Open or amend the ONE promotion pull request (testing into main).

Usage: promote_pr.py open | wait-merge <pr> | status <sha> <context> <state> <text>
(env GITHUB_TOKEN, GITHUB_REPOSITORY; open also TITLE, optional)

`open` reads the state from GitHub every time (the same contract as the hub's
promote.sh): no commit on testing that main lacks and no open PR is NOTHING (exit
0); exactly one open PR from testing into main is AMENDED (title and body); none is
CREATED; more than one is an error and nothing is touched. A title over 140
characters is refused. The body lists the commits, the tip and a table of the checks
the `main` ruleset requires, read from the tip commit (information only: the ruleset
blocks the merge). It never merges and never enables auto-merge. The last line printed
is `CREATED|AMENDED|NOTHING #N url`; the action, the number and the tip go to
GITHUB_OUTPUT and the job summary.

Why statuses: a pull request made with the default GITHUB_TOKEN starts no workflow, so
the checks that only pull_request workflows produce (`require-testing-branch`,
`Promotable: octarine-bins`) would never exist and the PR could never merge. The
build, sign, test and secrets checks of the testing tip come from its push runs and
are already there. `open` sets `require-testing-branch` itself, as a commit status,
after checking the very condition of require-testing-branch.yml (head ref testing,
this repository, base main). `Promotable` is NOT set here: the workflow's second job
runs the real binaries_promote.py --check on the PR's merge result and `status`
records its true result. `wait-merge` waits until GitHub has computed the merge result
of the PR (exit 1 when it conflicts). `status` posts one commit status (statuses
satisfy required contexts, and unlike check runs they do not depend on which check
suite of the commit takes them; see bump_checks.py for that problem).
"""

import os
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "00-lib"))
import ci  # noqa: E402

BASE, HEAD = "main", "testing"
TITLE_MAX = 140
# the contexts this workflow provides itself (the others come from the push runs)
GUARD = "require-testing-branch"
PROMOTABLE = "Promotable: octarine-bins"
OPENED = "Opened by the Promote to main workflow"


class Refuse(Exception):
    """A state in which nothing may be touched; the message says why."""


def subject(message):
    """The first line of a commit message."""
    return message.splitlines()[0] if message else ""


def cap(text, limit=TITLE_MAX):
    """`text` cut to `limit` characters, ending in `...` when it was cut."""
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def make_title(subjects, tip, custom=""):
    """The PR title: `custom` when given (refused when too long), else derived.

    One commit: its subject. Several: `Promote testing to main: N changes, tip <sha>`
    and the first two subjects. Capped at 140 characters. Raises Refuse for a
    custom title that is too long.
    """
    # an explicit title is taken as it is, or refused, never cut silently
    if custom:
        if len(custom) > TITLE_MAX:
            raise Refuse(f"the title is {len(custom)} characters, {TITLE_MAX} at most")
        return custom
    return cap(
        {0: "Promote testing to main", 1: subjects[0] if subjects else ""}.get(
            len(subjects),
            f"Promote testing to main: {len(subjects)} changes, tip {tip[:7]} "
            f"({'; '.join(subjects[:2])})",
        )
    )


def state_of(name, runs, statuses):
    """green, pending, red or missing for the context `name` of one commit.

    `runs` are the commit's check runs, `statuses` its combined-status entries. Only
    the newest check run of a name counts (a rerun replaces it). Red wins over
    pending, pending over green; no entry at all is missing.
    """
    mine = [r for r in runs if r["name"] == name]
    newest = [max(mine, key=lambda r: r["id"])] if mine else []

    def of_run(r):
        """State of a check run: unfinished is pending, good conclusions are green."""
        return (
            "pending"
            if r["status"] != "completed"
            else "green"
            if r["conclusion"] in ("success", "neutral", "skipped")
            else "red"
        )

    found = [of_run(r) for r in newest] + [
        {"success": "green", "pending": "pending"}.get(s["state"], "red")
        for s in statuses
        if s["context"] == name
    ]
    # the worst state decides; nothing found is missing
    return next((s for s in ("red", "pending", "green") if s in found), "missing")


def make_body(commits, ahead, tip, required, states):
    """The PR body: commits, tip, the table of required checks, the notes.

    `commits` are the compare answer's commits (oldest first), `states` maps each
    required context to its state; the two contexts this workflow provides show what
    provides them instead.
    """
    lines = [
        f"- `{c['sha'][:7]}` {subject(c['commit']['message'])}"
        for c in reversed(commits)
    ]
    more = [f"- ... and {ahead - len(commits)} more"] if ahead > len(commits) else []
    notes = {
        GUARD: "set by the Promote to main workflow (head `testing`, this repository, base `main`)",
        PROMOTABLE: "set by the workflow's second job: the real `--check` on this PR's merge result",
    }
    rows = [f"| `{c}` | {notes.get(c, states[c])} |" for c in required]
    return "\n".join(
        [
            f"Promotes `testing` to `main`: {ahead} commit(s), tip `{tip}`.",
            "",
            "## Commits",
            *lines,
            *more,
            "",
            "## Checks the `main` ruleset requires, at the tip when this ran",
            "| check | state |",
            "| --- | --- |",
            *rows,
            "",
            "Information only: the ruleset blocks the merge until every check is green.",
            f"`{PROMOTABLE}` is red while the build on `testing` has not finished. When "
            "the build and sign jobs are green, run the Promote to main workflow again "
            "(`gh workflow run promote-to-main.yml`): it amends this PR and checks "
            "again; a new push to `testing` needs the same.",
            "",
            OPENED,
        ]
    )


def required_contexts(gh, repo):
    """The status check contexts the ruleset of `main` requires, read live."""
    rules = gh.request("GET", f"/repos/{repo}/rules/branches/{BASE}").parsed_data
    return [
        c["context"]
        for rule in rules
        if rule["type"] == "required_status_checks"
        for c in rule["parameters"]["required_status_checks"]
    ]


def post_status(gh, repo, sha, context, state, text):
    """Post one commit status (`state` success, pending or failure) on `sha`."""
    run = os.environ.get("GITHUB_RUN_ID")
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    gh.request(
        "POST",
        f"/repos/{repo}/statuses/{sha}",
        json={
            "state": state,
            "context": context,
            "description": cap(text, 140),
            **({"target_url": f"{server}/{repo}/actions/runs/{run}"} if run else {}),
        },
    )
    ci.log.info(f"posted status {context}={state} on {sha[:7]}")


def promote(gh, repo, custom):
    """Decide and do: NOTHING, AMENDED or CREATED. Returns (action, pr), pr None for NOTHING.

    Raises Refuse for several open PRs or a bad title before anything is written.
    """
    owner = repo.split("/")[0]
    opened = gh.request(
        "GET",
        f"/repos/{repo}/pulls",
        params={"state": "open", "base": BASE, "head": f"{owner}:{HEAD}"},
    ).parsed_data
    cmp = gh.request("GET", f"/repos/{repo}/compare/{BASE}...{HEAD}").parsed_data
    ahead = cmp["ahead_by"]

    # more than one promotion PR is the owner's to untangle: touch nothing
    if len(opened) > 1:
        raise Refuse(
            f"{len(opened)} open PRs from {HEAD} into {BASE}, expected one: "
            + ", ".join(p["html_url"] for p in opened)
        )

    # no PR and nothing ahead: nothing to promote
    if not opened and ahead == 0:
        return "NOTHING", None
    tip = gh.request("GET", f"/repos/{repo}/commits/{HEAD}").parsed_data["sha"]
    subjects = [subject(c["commit"]["message"]) for c in reversed(cmp["commits"])]
    title = make_title(subjects, tip, custom)
    required = required_contexts(gh, repo)
    runs = gh.request(
        "GET", f"/repos/{repo}/commits/{tip}/check-runs", params={"per_page": 100}
    ).parsed_data["check_runs"]
    statuses = gh.request("GET", f"/repos/{repo}/commits/{tip}/status").parsed_data[
        "statuses"
    ]
    body = make_body(
        cmp["commits"],
        ahead,
        tip,
        required,
        {c: state_of(c, runs, statuses) for c in required},
    )

    # one open PR is amended, none is created
    if opened:
        pr = gh.request(
            "PATCH",
            f"/repos/{repo}/pulls/{opened[0]['number']}",
            json={"title": title, "body": body},
        ).parsed_data
        action = "AMENDED"
    else:
        pr = gh.request(
            "POST",
            f"/repos/{repo}/pulls",
            json={"title": title, "body": body, "head": HEAD, "base": BASE},
        ).parsed_data
        action = "CREATED"
    return action, pr


def guard(pr, repo):
    """True when the PR satisfies require-testing-branch.yml's condition."""
    return (
        pr["head"]["ref"] == HEAD
        and pr["head"]["repo"]["full_name"] == repo
        and pr["base"]["ref"] == BASE
    )


def cmd_open(gh, repo):
    """The `open` command; returns the exit status."""
    try:
        action, pr = promote(gh, repo, os.environ.get("TITLE", ""))
    except Refuse as e:
        ci.log.error(str(e))
        return 1
    ci.append_to("GITHUB_OUTPUT", f"action={action}")

    # nothing to do: say so and finish green
    if action == "NOTHING":
        ci.append_to(
            "GITHUB_STEP_SUMMARY", "Nothing to promote: main has all of testing."
        )
        ci.result("NOTHING testing has no commits that main lacks and no PR is open")
        return 0
    number, url, sha = pr["number"], pr["html_url"], pr["head"]["sha"]
    ci.append_to("GITHUB_OUTPUT", f"pr={str(number)}")
    ci.append_to("GITHUB_OUTPUT", f"sha={sha}")

    # the guard's own condition, checked on the PR the API returned
    if not guard(pr, repo):
        ci.log.error(f"#{number} does not satisfy the {GUARD} condition")
        return 1
    post_status(
        gh, repo, sha, GUARD, "success", "head testing, this repository, base main"
    )
    ci.append_to("GITHUB_STEP_SUMMARY", f"{action} {url} (tip {sha[:7]})")
    ci.result(f"{action} #{number} {url}")
    return 0


def cmd_wait_merge(gh, repo, number):
    """Wait until GitHub has computed the PR's merge result; 1 when it conflicts."""
    deadline = time.monotonic() + ci.int_env("MERGE_WAIT", 120)

    # the merge result is computed in the background; ask until it is known
    while True:
        pr = gh.request("GET", f"/repos/{repo}/pulls/{number}").parsed_data

        # known: mergeable or conflicting
        if pr["mergeable"] is not None:
            break

        # out of time: no merge result, so no honest check
        if time.monotonic() >= deadline:
            ci.log.error(f"#{number}: GitHub did not compute the merge result in time")
            return 1
        time.sleep(ci.int_env("MERGE_POLL", 3))

    # a conflict means there is no merge result to check
    if not pr["mergeable"]:
        ci.log.error(f"#{number} has merge conflicts with main")
        return 1
    ci.result(f"ref=refs/pull/{number}/merge")
    return 0


def main(argv=None):
    """Run one command; returns the exit status (API errors raise)."""
    ap = ci.arg_parser(__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("open")
    sub.add_parser("wait-merge").add_argument("pr")
    st = sub.add_parser("status")
    for a in ("sha", "context", "state", "text"):
        st.add_argument(a)
    args = ap.parse_args(argv)
    repo = os.environ["GITHUB_REPOSITORY"]
    gh = ci.github()  # keep the client: gh.rest only holds a weak reference to it

    match args.cmd:
        case "open":
            return cmd_open(gh, repo)
        case "wait-merge":
            return cmd_wait_merge(gh, repo, args.pr)
        case _:
            post_status(gh, repo, args.sha, args.context, args.state, args.text)
            return 0


# run only as a script, not when a test imports the module
if __name__ == "__main__":
    sys.exit(main())
