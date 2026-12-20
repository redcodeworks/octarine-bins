#!/usr/bin/env python3
"""Resolve the pinned dependencies of one Sunshine tag into src/sunshine/deps.json.

Usage: sunshine_deps.py <owner/name> <commit> [<deps.json>]   (default src/sunshine/deps.json)
(env UPSTREAM_BASE_URL, default https://github.com: replaces the host of every URL,
for the tests, which use local repositories)

A Sunshine tag pins its git submodules by commit (the gitlinks of its tree). This
script reads them for the tag's commit, follows the nested ones that the build needs
(moonlight-common-c's enet and nanors, build-deps' Vulkan headers), adds the
sources the prebuilt FFmpeg archive was built from (their license files only), finds
the release tag of LizardByte/build-deps that points at the build-deps commit and the
sha256 of its Linux x86_64 FFmpeg archive, and writes everything with pins.write_deps.
The weekly bump (bump_run.py) calls resolve() when Sunshine moves; fetch-submodules.sh
and fetch-prebuilt.sh in src/sunshine are the readers that fail the build when
anything differs. Nothing is guessed: a path that is not a submodule of the tag, a
missing release tag or a failing download ends the script with its own error.
"""

import hashlib
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "00-lib"))
import ci  # noqa: E402
import pins  # noqa: E402

BUILD_DEPS = "third-party/build-deps"
FFMPEG_SOURCES = f"{BUILD_DEPS}/third-party/FFmpeg"
PREBUILT_REPO = "LizardByte/build-deps"
PREBUILT_ASSET = "Linux-x86_64-ffmpeg.tar.gz"

# every submodule the Linux build uses, or whose sources the prebuilt archive was built
# from: path -> (the compile needs it, its license files). Everything else of
# .gitmodules (Windows and macOS code, documentation, the tray, tests) is not fetched.
SUBMODULES = {
    "third-party/Simple-Web-Server": (True, ["LICENSE"]),
    "third-party/glad": (True, ["LICENSE"]),
    "third-party/libdisplaydevice": (True, ["LICENSE"]),
    "third-party/libvirtualhid": (True, ["LICENSE.md"]),
    "third-party/lizardbyte-common": (True, ["LICENSE"]),
    "third-party/moonlight-common-c": (True, ["LICENSE.txt"]),
    "third-party/moonlight-common-c/enet": (True, ["LICENSE"]),
    "third-party/moonlight-common-c/nanors": (True, ["LICENSE"]),
    "third-party/plasma-wayland-protocols": (
        True,
        [
            "COPYING.LIB",
            "LICENSES/BSD-3-Clause.txt",
            "LICENSES/LGPL-2.1-or-later.txt",
            "LICENSES/MIT-CMU.txt",
            "LICENSES/MIT.txt",
        ],
    ),
    "third-party/wayland-protocols": (True, ["COPYING"]),
    "third-party/wlr-protocols": (True, ["unstable/wlr-screencopy-unstable-v1.xml"]),
    BUILD_DEPS: (True, ["LICENSE"]),
    f"{BUILD_DEPS}/third-party/FFmpeg/Vulkan-Headers": (True, ["LICENSE.md"]),
    f"{FFMPEG_SOURCES}/FFmpeg": (
        False,
        ["COPYING.GPLv2", "COPYING.LGPLv2.1", "LICENSE.md"],
    ),
    f"{FFMPEG_SOURCES}/x264": (False, ["COPYING"]),
    f"{FFMPEG_SOURCES}/x265_git": (
        False,
        [
            "COPYING",
            "source/dynamicHDR10/LICENSE.txt",
            "source/dynamicHDR10/json11/LICENSE.txt",
        ],
    ),
    f"{FFMPEG_SOURCES}/SVT-AV1": (
        False,
        ["LICENSE.md", "LICENSE-BSD2.md", "PATENTS.md"],
    ),
    f"{FFMPEG_SOURCES}/AMF": (False, ["LICENSE.txt"]),
}


def mapped(url):
    """`url` with the host of UPSTREAM_BASE_URL (default https://github.com)."""
    return os.environ.get("UPSTREAM_BASE_URL", "https://github.com") + url.removeprefix(
        "https://github.com"
    )


def git(directory, *args):
    """The stdout of `git -C directory args`, stripped; CalledProcessError on failure."""
    return subprocess.run(
        ["git", "-C", str(directory), *args],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


@ci.retry(on=(subprocess.CalledProcessError,))
def fetch(directory, url, commit):
    """Fetch `commit` of `url` into a new repository in `directory` (blobless, depth 1)."""
    Path(directory).mkdir(parents=True, exist_ok=True)
    git(directory, "init", "-q")
    git(
        directory,
        "fetch",
        "-q",
        "--depth",
        "1",
        "--filter=blob:none",
        mapped(url),
        commit,
    )
    got = git(directory, "rev-parse", "FETCH_HEAD^{commit}")

    # the server must hand back the commit that was asked for
    if got != commit:
        raise ValueError(f"{url} gave {got}, expected {commit}")


def gitmodules(directory, commit):
    """The `.gitmodules` of `commit` as {path: url}."""
    listing = git(
        directory,
        "config",
        "--blob",
        f"{commit}:.gitmodules",
        "--get-regexp",
        r"^submodule\..*\.(path|url)$",
    )
    values = {}

    # one line per key: `submodule.<name>.<path|url> <value>`
    for line in listing.splitlines():
        key, value = line.split(" ", 1)
        name, field = re.fullmatch(r"submodule\.(.*)\.(path|url)", key).groups()
        values.setdefault(name, {})[field] = value
    return {v["path"]: v["url"] for v in values.values()}


def gitlink(directory, commit, path):
    """The commit that the tree of `commit` records for the submodule `path`."""
    line = git(directory, "ls-tree", commit, "--", path)
    mode, kind, sha = line.split("\t")[0].split(" ") if line else ("", "", "")

    # a path that is no gitlink is not a submodule of this tag: nothing to pin
    if kind != "commit":
        raise ValueError(f"{path} is not a submodule of {commit}")
    return sha


@ci.retry(on=(OSError,))
def download_sha256(url):
    """The sha256 and the size of the file at `url`, streamed (never held in memory)."""
    digest = hashlib.sha256()
    size = 0
    with urllib.request.urlopen(url, timeout=60) as response:
        # the archive is 20 MB: read it in blocks
        while block := response.read(1 << 20):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def prebuilt_tag(commit):
    """The release tag of build-deps that points at `commit`.

    Raises ValueError when no tag does. When several do, the highest version wins
    (the build asks for the tag that `git describe --exact-match` finds).
    """
    listing = subprocess.run(
        [
            "git",
            "ls-remote",
            "--tags",
            mapped(f"https://github.com/{PREBUILT_REPO}.git"),
        ],
        check=True,
        text=True,
        capture_output=True,
    ).stdout

    plain, peeled = {}, {}

    # an annotated tag lists the tag object and then the commit it peels to (^{})
    for line in listing.splitlines():
        sha, ref = line.split("\t")
        name = ref.removeprefix("refs/tags/").removesuffix("^{}")
        (peeled if ref.endswith("^{}") else plain)[name] = sha
    peeled = {**plain, **peeled}
    tags = [t for t, sha in peeled.items() if sha == commit]

    # a commit without a release tag has no prebuilt archive
    if not tags:
        raise ValueError(f"{PREBUILT_REPO} has no tag at {commit}")
    return max(tags, key=ci.version)


def resolve(repo, commit):
    """The pinned dependencies of Sunshine `repo` at `commit`, as pins.SunshineDeps.

    Fetches (blobless, depth 1) the superproject and every submodule of SUBMODULES
    into a scratch directory, reads each recorded commit from the parent that
    records it, then looks up the build-deps release tag and hashes its archive.
    Raises ValueError for a path that is not a submodule of the tag or a missing
    release tag; network errors propagate after the retries.
    """
    with tempfile.TemporaryDirectory() as tmp:
        repos = {"": (Path(tmp) / "sunshine", f"https://github.com/{repo}.git", commit)}
        fetch(repos[""][0], repos[""][1], commit)
        modules = []

        # parents sort before their children, so a parent is fetched when its child comes
        for path in sorted(SUBMODULES):
            parent = max(
                (p for p in repos if p and path.startswith(p + "/")), default=""
            )
            directory, _, parent_commit = repos[parent]
            rel = path.removeprefix(parent + "/") if parent else path
            urls = gitmodules(directory, parent_commit)

            # a submodule that .gitmodules does not name cannot be fetched
            if rel not in urls:
                raise ValueError(
                    f"{path} is not in the .gitmodules of {parent or repo}"
                )
            sha = gitlink(directory, parent_commit, rel)
            fetch(Path(tmp) / path.replace("/", "_"), urls[rel], sha)
            repos[path] = (Path(tmp) / path.replace("/", "_"), urls[rel], sha)
            build, licenses = SUBMODULES[path]
            modules.append(
                {
                    "path": path,
                    "url": urls[rel],
                    "commit": sha,
                    "build": build,
                    "licenses": licenses,
                }
            )
        build_deps = repos[BUILD_DEPS][2]
        tag = prebuilt_tag(build_deps)
        url = f"https://github.com/{PREBUILT_REPO}/releases/download/{tag}/{PREBUILT_ASSET}"
        sha256, size = download_sha256(mapped(url))
    return pins.SunshineDeps.model_validate(
        {
            "submodules": modules,
            "prebuilt": {
                "repo": PREBUILT_REPO,
                "tag": tag,
                "commit": build_deps,
                "url": url,
                "sha256": sha256,
                "size": size,
            },
        }
    )


def main(argv=None):
    """Resolve the dependencies of the tag on the command line and write deps.json."""
    ap = ci.arg_parser(__doc__)
    ap.add_argument("repo", help="owner/name of the Sunshine repository")
    ap.add_argument("commit", help="the 40-hex commit of the tag")
    ap.add_argument("deps", nargs="?", default="src/sunshine/deps.json")
    args = ap.parse_args(argv)
    pins.write_deps(args.deps, resolve(args.repo, args.commit))
    ci.log.info(f"wrote {args.deps}")
    return 0


# run only as a script, not when a test imports the module
if __name__ == "__main__":
    sys.exit(main())
