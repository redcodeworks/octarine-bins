#!/usr/bin/env python3
"""Report one component job: the failure annotation and the step summary.

Usage: component_report.py error <component> <log>
       component_report.py summary <component> <log> <outcome>   (env GITHUB_STEP_SUMMARY)

`error` prints `::error title=component <name> failed in <step>::<one-line cause>`,
read from the podman build log (the last `STEP n/m: ...` line is the failing step, the
last line that says what went wrong is the cause). `summary` appends to the step
summary: the component, the outcome, the failing step, the pinned tag and commit
(src/<component>/upstream.env), the warnings of the build (`::warning::` lines: the\ncosmetic checks) and the last 30 lines of the log. It runs on the
runner's own python3 before anything else is installed, so it imports only the
standard library (not `ci`). Run from the repository root.
"""

import os
import re
import sys
from pathlib import Path

STEP = re.compile(r"STEP\s+\d+/\d+:\s*(.*)")
# what a build prints when something went wrong: our scripts, podman, compilers
OURS = re.compile(r"\b[\w-]+\.sh: ")
CAUSE = re.compile(r"error|fail|\bnot found\b|missing|unresolved", re.I)


def lines_of(log):
    """The non-empty lines of the log file, or none when there is no log."""
    if not Path(log).is_file():
        return []
    return [l.rstrip() for l in Path(log).read_text(errors="replace").splitlines() if l.strip()]


def failing_step(lines):
    """The text of the last `STEP n/m: ...` line (cut at 100 characters), or 'unknown'."""
    steps = [m.group(1) for line in lines if (m := STEP.search(line))]
    return steps[-1][:100] if steps else "unknown (before the first build step)"


def cause(lines):
    """The most telling line as one short line.

    A message of one of our scripts (`stage.sh: ...`) wins; else the last line that
    names an error; else the last line.
    """
    # a warning is not the cause of a failure
    lines = [line for line in lines if "::warning::" not in line]
    ours = [line for line in lines if OURS.search(line)]
    hits = ours or [line for line in lines if CAUSE.search(line)]
    return (hits or lines or ["no output"])[-1].strip()[:200]


def warnings_in(lines):
    """The `::warning::` lines of the log, without the prefix (the cosmetic findings)."""
    return [l.split("::warning::", 1)[1] for l in lines if "::warning::" in l]


def pin(component):
    """`<tag> (<commit>)` from src/<component>/upstream.env, or 'not pinned'."""
    env = Path("src") / component / "upstream.env"
    values = (
        dict(re.findall(r"^(UPSTREAM_TAG|UPSTREAM_COMMIT)=(\S+)", env.read_text(), re.M))
        if env.is_file()
        else {}
    )
    return (
        f"{values['UPSTREAM_TAG']} ({values['UPSTREAM_COMMIT']})"
        if len(values) == 2
        else "not pinned"
    )


def main(argv):
    """Print the annotation (`error`) or write the step summary (`summary`)."""
    mode, component, log = argv[0], argv[1], argv[2]
    lines = lines_of(log)

    # one line a reader can act on, in the annotation and the log
    if mode == "error":
        # a newline in a title or message would end the annotation
        print(
            f"::error title=component {component} failed in {failing_step(lines)}::{cause(lines)}",
            flush=True,
        )
        return 0
    outcome = argv[3]
    failed = outcome != "success"
    body = [
        f"### Component {component}: {outcome}",
        f"- pinned: {pin(component)}",
        *([f"- failing step: {failing_step(lines)}", f"- cause: {cause(lines)}"] if failed else []),
        *[f"- warning: {w}" for w in warnings_in(lines)],
        "",
        "Last 30 lines of the build log:",
        "```",
        *lines[-30:],
        "```",
    ]
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a") as f:
            f.write("\n".join(body) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
