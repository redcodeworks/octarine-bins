"""`just install-local`: the real flow (digest, verify, safe unpack, stage, rewrite, install) against a fabricated image.

skopeo and sudo are fakes (tests/fakes/local; cosign is tests/fakes/cosign), everything else is the real code: local/install_local.py into
local/install_files.py. No network, no root. The root part runs as the test user (the fake sudo turns `--mode root` into `--mode user`),
so the chown to root is the one thing these tests cannot see.
"""

import hashlib
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from conftest import FAKES, ROOT
from local_helpers import elf, good_members, image

sys.path.insert(0, str(ROOT / "local"))
import install_local  # noqa: E402

SCRIPT = ROOT / "local" / "install_local.py"
FILES = ROOT / "local" / "install_files.py"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """The environment of a run: fakes on PATH, a fresh HOME, the fabricated good image; returns an object with run() and the paths."""
    home = tmp_path / "home"
    home.mkdir()
    prefix = tmp_path / "prefix"
    prefix.mkdir()
    state = {
        "PATH": f"{FAKES / 'local'}:{FAKES}:{os.environ['PATH']}",
        "HOME": str(home),
        "LOG": str(tmp_path / "log"),
        "RETRY_DELAY": "0",
        "TMPDIR": str(tmp_path),
    }
    monkeypatch.setenv("HOME", str(home))

    class Env:
        """Paths and a runner."""

        def __init__(self):
            self.home, self.prefix, self.tmp, self.vars = home, prefix, tmp_path, state
            self.log = Path(state["LOG"])
            self.members = good_members()
            self.img = None

        def build(self, members=None):
            """Write the image (default: the good one)."""
            self.img = image(tmp_path, members or self.members)

        def run(self, *args, answers="y\ny\n", extra=None):
            """Run install_local.py with `args` and `answers` on stdin; returns the CompletedProcess."""
            self.img or self.build()
            e = {**os.environ, **state, "IMG_DIR": str(self.img), **(extra or {})}
            return subprocess.run([sys.executable, "-I", str(SCRIPT), "--prefix", str(prefix), *args], input=answers, capture_output=True, text=True, env=e)

        def log_text(self):
            """The calls the fakes logged."""
            return self.log.read_text() if self.log.exists() else ""

    return Env()


def test_installs_everything(env):
    """A full install: digest used for verify and copy, ghostty paths rewritten, binary identical, extest under HOME, a rerun skips and a change keeps a backup."""
    r = env.run()
    assert r.returncode == 0, r.stderr
    log = env.log_text()
    digest = "sha256:" + hashlib.sha256((env.img / "manifest.json").read_bytes()).hexdigest()
    assert f"cosign verify --key {ROOT / 'cosign.pub'} ghcr.io/redcodeworks/octarine-bins@{digest}" in log
    assert f"skopeo copy docker://ghcr.io/redcodeworks/octarine-bins@{digest} dir:" in log
    assert log.count("sudo ") == 1 and "--sums-sha256" in log

    assert os.access(env.prefix / "bin/scx_rusty", os.X_OK)
    ghostty = env.prefix / "bin/ghostty"
    assert ghostty.read_bytes() == b"\x7fELF fake ghostty binary"
    desktop = (env.prefix / "share/applications/com.mitchellh.ghostty.desktop").read_text()
    assert f"Exec={env.prefix}/bin/ghostty --gtk-single-instance=true" in desktop and f"TryExec={env.prefix}/bin/ghostty" in desktop
    assert f"ExecStart={env.prefix}/bin/ghostty" in (env.prefix / "lib/systemd/user/app-com.mitchellh.ghostty.service").read_text()
    assert (env.prefix / "share/ghostty/themes/Some Theme").is_file()
    assert (env.prefix / "share/licenses/octarine-bins/scx/scx-LICENSE").is_file()
    assert not any("/usr/bin/ghostty" in p.read_text() for p in env.prefix.rglob("*") if p.is_file() and p.name != "ghostty")
    lib = env.home / ".local/lib/extest"
    assert (lib / "lib64/libextest.so").is_file() and (lib / "lib/libextest.so").is_file()
    assert "ReloadConfig" in r.stdout and "No scx scheduler was started" in r.stdout

    again = env.run()
    assert "0 new, 0 replaced" in again.stdout and "installed: 0 written" in again.stdout

    (env.prefix / "bin/scx_rusty").write_bytes(b"old")
    assert env.run().returncode == 0
    assert (env.prefix / "bin/scx_rusty").read_bytes() == b"\x7fELF fake scheduler"
    assert [p.read_bytes() for p in (env.prefix / "bin").glob("scx_rusty.before-*")] == [b"old"]


def test_dry_run_writes_nothing_and_never_uses_sudo(env):
    """--dry-run prints the plan and leaves prefix and HOME empty."""
    r = env.run("--dry-run")
    assert r.returncode == 0 and "dry run" in r.stdout and "files" in r.stdout
    assert not any(env.prefix.iterdir()) and not (env.home / ".local").exists()
    assert "sudo" not in env.log_text()


def test_extest_alone_needs_no_sudo(env):
    """Only extest requested: no sudo call, the libraries land in the extest dir."""
    assert env.run("extest").returncode == 0
    assert "sudo" not in env.log_text()
    assert (env.home / ".local/lib/extest/lib64/libextest.so").is_file() and not any(env.prefix.iterdir())


def test_unverified_image_installs_nothing(env):
    """A cosign failure stops before any copy or install."""
    r = env.run(extra={"COSIGN_MODE": "badsig"})
    assert r.returncode == 1 and "signature is NOT verified" in r.stderr
    assert "skopeo copy" not in env.log_text() and not any(env.prefix.iterdir())


def test_a_newer_glibc_than_the_steam_runtime_warns_and_defaults_to_no(env):
    """extest needing GLIBC_2.38: the warning names the ceiling and an empty answer skips extest."""
    env.members = good_members(extest_glibc=("2.17", "2.38"))
    r = env.run("extest", answers="\n")
    assert "ceiling 2.38 > 2.34" in r.stderr and "skipped the user part" in r.stdout
    assert not (env.home / ".local").exists()


@pytest.mark.parametrize(
    ("member", "message"),
    [
        (("/etc/evil", b"x", {}), "absolute path"),
        (("a/../../evil", b"x", {}), "unsafe path"),
        (("dev", None, {"type": tarfile.CHRTYPE}), "special file"),
        (("hard", None, {"type": tarfile.LNKTYPE, "linkname": "COMPONENTS"}), "special file"),
        (("link", None, {"type": tarfile.SYMTYPE, "linkname": "../../etc/passwd"}), "points out"),
        (("abslink", None, {"type": tarfile.SYMTYPE, "linkname": "/etc/passwd"}), "points out"),
        (("suid", b"x", {"mode": 0o4755}), "setuid"),
    ],
)
def test_the_extractor_refuses(env, member, message):
    """Each unsafe member of the layer stops the run with its reason and installs nothing."""
    env.build([*good_members(), member])
    r = env.run()
    assert r.returncode == 1 and message in r.stderr
    assert not any(env.prefix.iterdir())


def test_a_component_missing_from_the_image(env):
    """No COMPONENTS file, or a requested component the image lacks, is an error."""
    env.build([m for m in good_members() if m[0] != "COMPONENTS"])
    assert "COMPONENTS is missing" in env.run().stderr
    env.build([("COMPONENTS", b"scx\n", {}), *[m for m in good_members() if m[0].startswith("scx/")]])
    assert "component ghostty is not in this image" in env.run().stderr


def test_a_stale_exe_path_in_an_unexpected_file_fails(env):
    """/usr/bin/ghostty in a file that is not rewritten fails the stage."""
    stray = ("ghostty/root/usr/share/ghostty/notes.txt", b"run /usr/bin/ghostty\n", {})
    listing = [m for m in good_members() if m[0] == "ghostty/FILES"][0][1] + b"usr/share/ghostty/notes.txt\n"
    env.build([("ghostty/FILES", listing, {}) if m[0] == "ghostty/FILES" else m for m in [*good_members(), stray]])
    r = env.run("ghostty")
    assert r.returncode == 1 and "notes.txt still names /usr/bin/ghostty" in r.stderr


def stage(tmp, files):
    """A stage directory for install_files.py from {path: bytes}; returns (stage, sums sha256)."""
    src = tmp / "srcfiles"
    src.mkdir(exist_ok=True)
    mapping = {}
    for rel, data in files.items():
        (src / rel.replace("/", "_")).write_bytes(data)
        mapping[rel] = src / rel.replace("/", "_")
    out = tmp / "stage"
    return out, install_local.write_stage(mapping, out, "/x", rewrite=False)


def install(stage_dir, dest, *extra):
    """Run install_files.py in user mode."""
    return subprocess.run([sys.executable, "-I", str(FILES), "--mode", "user", "--stage", str(stage_dir), "--dest", str(dest), *extra], capture_output=True, text=True)


def test_the_installer_writes_nothing_when_the_stage_is_wrong(tmp_path):
    """A hash mismatch, a FILES entry that is not in the stage and a SUMS file that is not the named one each stop it before any write."""
    dest = tmp_path / "dest"
    dest.mkdir()
    out, sums = stage(tmp_path, {"a": b"1", "b": b"2"})
    (out / "files/b").write_bytes(b"tampered")
    assert "does not match SHA256SUMS" in install(out, dest).stderr
    (out / "files/b").write_bytes(b"2")
    (out / "FILES").write_text("a\nb\nc\n")
    assert "differ" in install(out, dest).stderr
    (out / "FILES").write_text("a\nb\n")
    assert "not the file the command line names" in install(out, dest, "--sums-sha256", "0" * 63 + "1").stderr
    assert not any(dest.iterdir())
    assert install(out, dest, "--sums-sha256", sums).returncode == 0 and (dest / "b").read_bytes() == b"2"


def test_the_installer_refuses_symlinks(tmp_path):
    """A symlink as a destination file, a symlinked directory below the anchor and a symlink in the stage are refused, and nothing is written elsewhere."""
    dest = tmp_path / "dest"
    (dest / "sub").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    out, _ = stage(tmp_path, {"sub/f": b"1", "g": b"2"})
    (dest / "g").symlink_to(elsewhere / "g")
    assert "not a regular file" in install(out, dest).stderr
    (dest / "g").unlink()
    (dest / "sub").rmdir()
    (dest / "sub").symlink_to(elsewhere)
    assert "symlink or not a directory" in install(out, dest).stderr
    (dest / "sub").unlink()
    (out / "files/g").unlink()
    (out / "files/g").symlink_to(elsewhere)
    assert "cannot open" in install(out, dest).stderr
    assert not any(elsewhere.iterdir())


def test_the_glibc_ceiling(tmp_path):
    """The parser reads 64-bit and 32-bit ELF files, takes the highest version, and a real system binary parses."""
    for wide in (True, False):
        f = tmp_path / f"lib{wide}.so"
        f.write_bytes(elf(["2.2.5", "2.34", "2.9"], wide=wide))
        assert install_local.glibc_ceiling(f) == (2, 34)
    assert install_local.glibc_ceiling(tmp_path / "libTrue.so") == (2, 34)
    (tmp_path / "text").write_text("not elf")
    assert install_local.glibc_ceiling(tmp_path / "text") is None
    assert isinstance(install_local.glibc_ceiling("/usr/bin/env"), tuple)
