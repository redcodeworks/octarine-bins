"""The Sunshine dependency pins, writer into reader.

The REAL resolver (sunshine_deps.resolve, what the weekly bump runs) reads a set of
local git repositories that stand in for GitHub (a Sunshine tag with its submodules,
the nested ones and the build-deps repository with a release archive), pins.write_deps
writes deps.json, and the REAL build scripts of src/sunshine (fetch-source.sh,
fetch-submodules.sh, fetch-prebuilt.sh) read it back: they must produce the checkout
and fail on any mismatch. UPSTREAM_BASE_URL points every URL at the local repositories.
"""

import io
import subprocess
import tarfile

import pytest

import pins
import sunshine_deps
from conftest import ROOT

TAG = "v2026.1.1"
SUBMODULES = sunshine_deps.SUBMODULES
CONFIG = (
    '#define FFMPEG_CONFIGURATION "--enable-gpl --enable-vaapi '
    "--enable-encoder='h264_vaapi,hevc_vaapi,av1_vaapi'\"\n"
)


def git(directory, *args):
    """Run git in `directory` (a fixed identity) and return its stripped stdout."""
    return subprocess.run(
        [
            "git",
            "-C",
            str(directory),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            *args,
        ],
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


def owner_name(path):
    """The fake GitHub owner/name of the submodule at `path` (its last segment)."""
    name = path.rsplit("/", 1)[-1]
    return ("LizardByte" if name == "build-deps" else "test") + f"/{name}"


def make_repo(base, owner_repo, files, children):
    """Create the repository base/<owner/name>.git and return its commit.

    `files` are written with their own path as content; `children` maps a relative
    submodule path to (url, commit): each becomes a gitlink plus a .gitmodules entry.
    """
    directory = base / f"{owner_repo}.git"
    directory.mkdir(parents=True)
    git(directory, "init", "-q")
    git(directory, "config", "uploadpack.allowFilter", "true")
    git(directory, "config", "uploadpack.allowAnySHA1InWant", "true")

    # the files every license list names
    for f in files:
        (directory / f).parent.mkdir(parents=True, exist_ok=True)
        (directory / f).write_text(f"{owner_repo} {f}\n")

    # one gitlink and one .gitmodules section per child
    modules = ""
    for rel, (url, commit) in children.items():
        git(directory, "update-index", "--add", "--cacheinfo", f"160000,{commit},{rel}")
        modules += f'[submodule "{rel}"]\n\tpath = {rel}\n\turl = {url}\n'
    (directory / ".gitmodules").write_text(modules or "# none\n")
    git(directory, "add", ".gitmodules", *files)
    git(directory, "commit", "-q", "-m", "x")
    return git(directory, "rev-parse", "HEAD")


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    """Local stand-ins for the Sunshine tag, its submodules and the FFmpeg archive.

    Returns (base, commit of the Sunshine tag, {path: commit of that submodule}).
    """
    base = tmp_path / "base"
    commits = {}

    # children before parents, so every gitlink points at an existing commit
    for path in sorted(SUBMODULES, reverse=True):
        children = {
            p[len(path) + 1 :]: (
                f"https://github.com/{owner_name(p)}.git",
                commits[p],
            )
            for p in SUBMODULES
            if p.startswith(path + "/")
            and not any(
                q.startswith(path + "/") and p.startswith(q + "/") for q in SUBMODULES
            )
        }
        commits[path] = make_repo(base, owner_name(path), SUBMODULES[path][1], children)

    # the superproject records the top-level submodules; the tag is the pin
    top = {
        p: (f"https://github.com/{owner_name(p)}.git", commits[p])
        for p in SUBMODULES
        if "/" not in p.removeprefix("third-party/")
    }
    sunshine = make_repo(base, "test/sunshine", ["LICENSE", "NOTICE"], top)
    git(base / "test/sunshine.git", "tag", TAG)
    git(base / "LizardByte/build-deps.git", "tag", "v2026.9.9")

    # the release archive of build-deps: the static libraries and the configuration
    release = base / f"LizardByte/build-deps/releases/download/v2026.9.9"
    release.mkdir(parents=True)
    with tarfile.open(release / "Linux-x86_64-ffmpeg.tar.gz", "w:gz") as tar:
        for name in (
            "libavcodec.a",
            "libavutil.a",
            "libswscale.a",
            "libcbs.a",
            "libx264.a",
            "libx265.a",
            "libSvtAv1Enc.a",
        ):
            data = b"!<arch>\n"
            info = tarfile.TarInfo(f"ffmpeg/lib/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo("ffmpeg/include/config.h")
        info.size = len(CONFIG)
        tar.addfile(info, io.BytesIO(CONFIG.encode()))
    monkeypatch.setenv("UPSTREAM_BASE_URL", f"file://{base}")
    return base, sunshine, commits


def run(script, *args, **kw):
    """Run a bash script of src/sunshine or src/lib; returns the CompletedProcess."""
    return subprocess.run(
        ["bash", str(ROOT / "src" / script), *map(str, args)],
        capture_output=True,
        text=True,
        **kw,
    )


def test_real_pin_files_load_and_agree():
    """The committed deps.json passes the reader's checks and the Sunshine pin loads."""
    deps = pins.load_deps(ROOT / "src/sunshine/deps.json")
    pin = pins.load_upstream(ROOT / "src/sunshine/upstream.env")
    assert pin.tag and len(pin.commit) == 40

    # every path the resolver knows is pinned, and nothing else
    assert [m.path for m in deps.submodules] == sorted(SUBMODULES)


def test_sunshine_release_tags_sort_by_date():
    """The tags are dates, not semantic versions; the weekly check compares them right."""
    import ci

    assert ci.version("v2026.1216.54335") > ci.version("v2026.914.233613")
    assert ci.version("v2026.914.233613") > ci.version("v2025.924.154138")


def test_resolver_writes_what_the_build_scripts_read(upstream, tmp_path):
    """The resolver's deps.json gives the exact checkout and the verified archive."""
    base, sunshine, commits = upstream
    deps = sunshine_deps.resolve("test/sunshine", sunshine)
    assert {m.path: m.commit for m in deps.submodules} == commits
    assert deps.prebuilt.tag == "v2026.9.9"
    assert deps.prebuilt.commit == commits["third-party/build-deps"]
    path = tmp_path / "deps.json"
    pins.write_deps(path, deps)

    # the pinned tag, then its submodules, then the archive
    env = tmp_path / "upstream.env"
    env.write_text(
        f"UPSTREAM_REPO=test/sunshine\nUPSTREAM_TAG={TAG}\nUPSTREAM_COMMIT={sunshine}\n"
    )
    src = tmp_path / "src"
    assert run("lib/fetch-source.sh", env, src).returncode == 0
    done = run("sunshine/fetch-submodules.sh", path, src)
    assert done.returncode == 0, done.stderr

    # a build submodule is complete, a source of the archive has its license files only
    assert (src / "third-party/moonlight-common-c/enet/LICENSE").is_file()
    ffmpeg = src / "third-party/build-deps/third-party/FFmpeg/FFmpeg"
    assert (ffmpeg / "COPYING.GPLv2").is_file()
    prebuilt = tmp_path / "prebuilt"
    got = run("sunshine/fetch-prebuilt.sh", path, prebuilt)
    assert got.returncode == 0, got.stderr
    assert (prebuilt / "ffmpeg/lib/libavcodec.a").is_file()


def test_a_moved_pin_fails_the_build_scripts(upstream, tmp_path):
    """A commit or a sha256 that is not what upstream records stops the build."""
    base, sunshine, commits = upstream
    path = tmp_path / "deps.json"
    pins.write_deps(path, sunshine_deps.resolve("test/sunshine", sunshine))
    env = tmp_path / "upstream.env"
    env.write_text(
        f"UPSTREAM_REPO=test/sunshine\nUPSTREAM_TAG={TAG}\nUPSTREAM_COMMIT={sunshine}\n"
    )
    src = tmp_path / "src"
    assert run("lib/fetch-source.sh", env, src).returncode == 0

    # a submodule commit the tag does not record
    bad = path.read_text().replace(commits["third-party/glad"], "f" * 40)
    (tmp_path / "bad.json").write_text(bad)
    result = run("sunshine/fetch-submodules.sh", tmp_path / "bad.json", src)
    assert result.returncode == 1
    assert "third-party/glad" in result.stderr

    # an archive whose sha256 differs from the pin
    deps = pins.load_deps(path)
    wrong = deps.model_copy(
        update={"prebuilt": deps.prebuilt.model_copy(update={"sha256": "0" * 64})}
    )
    pins.write_deps(tmp_path / "wrong.json", wrong)
    result = run("sunshine/fetch-prebuilt.sh", tmp_path / "wrong.json", tmp_path / "p")
    assert result.returncode == 1
    assert "sha256" in result.stderr
