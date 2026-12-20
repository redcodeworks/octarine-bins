#!/usr/bin/env python3
"""The fast sanity check: the first step of the required `test` job (about 10 s).

Every repo path a Containerfile copies in is listed in that image's `ci.inputs` (a
path missing there would let a change skip the build and `testing` be promoted stale):
that is the only error. A shell script that does not parse (`bash -n`) is a WARNING:
the build stage that runs it fails with the real message. Python and workflow files
are not parsed here, a broken one fails at its first use. Run from the repository
root.
"""

import re
import subprocess
import sys
from itertools import chain
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "00-lib"))
import ci  # noqa: E402


def tracked(pattern):
    """The tracked files matching the git pathspec `pattern`.

    Asks `git ls-files`, so untracked files are not checked; raises
    CalledProcessError outside a git checkout.
    """
    out = subprocess.run(
        ["git", "ls-files", pattern], capture_output=True, text=True, check=True
    ).stdout

    return out.splitlines()


def line_sources(containerfile, words, stages, contexts):
    """The repo paths one Containerfile line takes in, and what cannot be resolved.

    `words` is the split line, `stages` the names of the Containerfile's build
    stages, `contexts` the named `--build-context`s (name to repo path, read from the
    Justfile). Returns (paths, problems): a COPY/ADD gives the paths it takes from the
    Containerfile's directory or from a named context; `--from=<stage>` is another
    stage, not the repo. A bind mount in a RUN line, an unknown `--from` and an
    argument with a variable or URL are problems, never ignored. Other lines give
    ([], []).
    """
    # only COPY, ADD and a bind-mounting RUN can take repo paths in
    match words[0].upper():
        case "RUN" if any(w.startswith("--mount=") and "type=bind" in w for w in words):
            return [], [
                f"{containerfile}: RUN --mount=type=bind is not checked by sanity.py; extend line_sources: {' '.join(words)}"
            ]
        case "COPY" | "ADD":
            # the options of the instruction (--from=..., --chown=...)
            flags = [w for w in words[1:] if w.startswith("--")]

            # the last argument is the destination, the rest are sources
            args = [w for w in words[1:] if not w.startswith("--")][:-1]

            # the --from= flag names another stage or a build context
            source = next(
                (f.removeprefix("--from=") for f in flags if f.startswith("--from=")),
                None,
            )
            # a copy from another stage takes nothing from the repo; neither does one whose --from is a build argument (`--from=${SCX_FROM}`: a stage, or the
            # component tree that CI built on another runner and passes as a named context, which holds no repository path)
            if source in stages or (source is not None and "$" in source):
                return [], []

            # a --from that is neither a stage nor a context cannot be resolved
            if source is not None and source not in contexts:
                return [], [
                    f"{containerfile}: --from={source} is neither a stage nor a --build-context of the Justfile"
                ]
            base = Path(contexts[source]) if source else Path(containerfile).parent

            # variables and URLs cannot be resolved statically: report them
            unchecked = [
                a
                for a in args
                if "$" in a or a.startswith(("http://", "https://", "<<"))
            ]
            # Path drops a trailing "/." so `.` is the directory itself
            return [str(base / a) for a in args if a not in unchecked], [
                f"{containerfile}: cannot check the source '{a}'" for a in unchecked
            ]
        case _:
            return [], []


def copied_paths(containerfile, contexts):
    """The repo paths a Containerfile copies in, and the problems found on the way.

    `containerfile` is its path, `contexts` the named build contexts of the Justfile.
    Returns (paths, problems); what cannot be resolved is a problem, never ignored.
    """
    text = Path(containerfile).read_text().replace("\\\n", " ")

    # the instruction lines, split into words; comments and blank lines are not code
    lines = [
        line.split()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]

    # the names of the stages (`FROM image AS name`), which COPY --from= may name
    stages = {
        w[3]
        for w in lines
        if w[0].upper() == "FROM" and len(w) > 3 and w[2].upper() == "AS"
    }

    # one (paths, problems) pair per line, then joined into two lists
    per_line = [line_sources(containerfile, words, stages, contexts) for words in lines]

    # all paths, then all problems, over every line
    return list(chain.from_iterable(p for p, _ in per_line)), list(
        chain.from_iterable(f for _, f in per_line)
    )


def image_problems(containerfile, contexts):
    """The problems of one image's Containerfile, as a list of messages.

    Every path it copies in must be one of (or inside one of) the image's
    `ci.inputs`, or a change to it would not rebuild the image. A directory without
    inputs is a problem too.
    """
    directory = containerfile.split("/")[0]

    # an unknown image directory is reported instead of crashing the whole check
    try:
        listed = ci.inputs(directory)
    except ValueError as e:
        return [f"{containerfile}: {e}"]
    paths, errors = copied_paths(containerfile, contexts)

    # the unresolved lines, then every copied path that no input covers
    return [
        *errors,
        *(
            f"{containerfile} copies '{p}', which is not in ci.inputs('{directory}'): a change to it would not rebuild the image"
            for p in paths
            if not any(p == i or p.startswith(i + "/") for i in listed)
        ),
    ]


def input_problems(justfile="Justfile"):
    """Every image's `image_problems`, in one list.

    `justfile` is where the named `--build-context`s are read from.
    """
    contexts = dict(
        re.findall(r"--build-context\s+(\w+)=(\S+)", Path(justfile).read_text())
    )

    # the problems of every tracked Containerfile, in one list
    return list(
        chain.from_iterable(
            image_problems(containerfile, contexts)
            for containerfile in tracked("*/Containerfile")
        )
    )


def bash_problem(path):
    """`bash -n <path>` as a problem message, or None when the script parses."""
    return (
        f"bash -n {path}"
        if subprocess.run(["bash", "-n", path]).returncode != 0
        else None
    )


def problems():
    """The shell scripts that do not parse (`bash -n`), as messages (warnings).

    Python files and workflow files are not parsed here: a broken one fails at its
    first use (a workflow file issue shows at once, a Python file when it runs).
    Returns a list of messages, empty when all is well.
    """
    # one message or None per file, then the messages alone
    return [m for m in map(bash_problem, tracked("*.sh")) if m]


def main(argv=None):
    """Run the sanity checks from the repository root; log each problem as an error.

    Returns 0 when all checks pass and 1 when there is any problem.
    """
    ci.arg_parser(__doc__).parse_args(argv)
    found = input_problems()

    # a script that does not parse is a warning: the stage that runs it fails anyway
    for w in problems():
        ci.log.warning(w)

    # one error line per problem, so a run shows all of them at once
    for p in found:
        ci.log.error(p)

    # a quiet success is easy to miss: say it
    if not found:
        ci.log.info("sanity: all checks passed")
    return 1 if found else 0


# run only as a script, not when a test imports the module
if __name__ == "__main__":
    sys.exit(main())
