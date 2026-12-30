#!/usr/bin/env python3
"""The installer half of `just install-local`: copy a verified stage into a directory, as root or as the user.

    python3 -I local/install_files.py --mode root|user --stage DIR --dest DIR [--anchor DIR] [--sums-sha256 HEX] [--dry-run]

The stage (written by install_local.py) holds `files/<path>`, `FILES` (the paths, one per line) and `SHA256SUMS` (`<sha256>  <path>`). The
script copies exactly the files named in FILES to `<dest>/<path>` and nothing else. Reviewed text, standard library only, no network.

Order: (1) check the stage, writing nothing: SHA256SUMS names the same paths as FILES, each file is a regular file that is not a symlink, has
no setuid/setgid/sticky bit and has the recorded hash (every file is read ONCE into memory, and the bytes that were hashed are the bytes
written); (2) plan the destinations, writing nothing: a path that is a symlink or a directory is refused, a symlinked directory below the
anchor is refused; (3) with --dry-run print the plan and stop, else write. Any failure in (1) or (2) writes nothing. A failure in (3) (disk
full) leaves the files written so far, each with its `.before-<time>` backup.

Write: every file goes to a temporary name in its directory and is renamed over the destination (a running binary is not overwritten in
place), owner root:root in root mode, mode 0755 when the staged file is executable, else 0644. A destination with the same content (and
owner and mode) is skipped. A replaced file is kept as `<file>.before-<UTC time>` (a hard link, so nothing is copied). Directories are
created 0755. Directories are opened one component at a time with O_NOFOLLOW below the anchor (a symlinked directory is an error; the
anchor itself is resolved once, because /usr/local is a symlink on an ostree system). Root mode runs restorecon when SELinux enforces.

--mode root needs euid 0 (except with --dry-run) and --sums-sha256 (the sha256 of the SHA256SUMS file, so the command line the user
confirmed names the stage that is installed). --mode user changes no owner and does not run restorecon.
"""

import argparse
import hashlib
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

os.environ["PATH"] = "/usr/sbin:/usr/bin:/sbin:/bin"
RESTORECON = ("/usr/sbin/restorecon", "/sbin/restorecon", "/usr/bin/restorecon")


def die(message):
    """Print the reason and exit 1; nothing has been written when this is called before the write phase."""
    print(f"install_files: {message}", file=sys.stderr)
    sys.exit(1)


def split_path(rel):
    """The components of a stage path, or die: relative, no empty, `.` or `..` component, no control character."""
    parts = rel.split("/")
    bad = rel.startswith("/") or any(p in ("", ".", "..") for p in parts) or any(ord(c) < 32 or ord(c) == 127 for c in rel)
    return die(f"unsafe path in the stage: {rel!r}") if bad else parts


def read_regular(path):
    """(bytes, mode) of a regular file opened with O_NOFOLLOW (a symlink or other file type is an error)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as e:
        die(f"cannot open {path} (a symlink is refused): {e}")
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            die(f"{path} is not a regular file")
        return f.read(), st.st_mode


def load_stage(stage, sums_sha256):
    """The stage as {path: (bytes, executable)}, fully verified, or die."""
    files_bytes, sums_bytes = (Path(stage, n).read_bytes() for n in ("FILES", "SHA256SUMS"))
    if sums_sha256 and hashlib.sha256(sums_bytes).hexdigest() != sums_sha256:
        die("SHA256SUMS is not the file the command line names (the stage changed after the plan)")
    listed = files_bytes.decode().splitlines()
    sums = {}
    for line in sums_bytes.decode().splitlines():
        digest, sep, rel = line.partition("  ")
        if not sep or len(digest) != 64 or digest in ("", "0" * 64):
            die(f"SHA256SUMS line is malformed: {line!r}")
        if rel in sums:
            die(f"SHA256SUMS names {rel!r} twice")
        sums[rel] = digest
    if len(set(listed)) != len(listed):
        die("FILES names a path twice")
    if not listed or set(listed) != set(sums):
        extra = sorted(set(listed) ^ set(sums))
        die(f"FILES and SHA256SUMS differ (or are empty): {extra[:5]}")
    data = {}
    for rel in listed:
        split_path(rel)
        content, mode = read_regular(Path(stage, "files", *rel.split("/")))
        if mode & 0o7000:
            die(f"{rel} has a setuid, setgid or sticky bit")
        if hashlib.sha256(content).hexdigest() != sums[rel]:
            die(f"{rel} does not match SHA256SUMS")
        data[rel] = (content, bool(mode & 0o111))
    return data


def open_dir(fd, name, create):
    """The directory `name` below the open directory `fd` (O_NOFOLLOW), created 0755 when `create`; None when absent and not `create`."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        return os.open(name, flags, dir_fd=fd)
    except FileNotFoundError:
        if not create:
            return None
    except OSError as e:
        die(f"{name!r} is a symlink or not a directory ({e.strerror})")
    os.mkdir(name, 0o755, dir_fd=fd)
    new = os.open(name, flags, dir_fd=fd)
    os.fchmod(new, 0o755)
    return new


def walk_dirs(anchor_fd, parts, create):
    """The fd of the directory made of `parts` below the anchor (None when a component is absent and not `create`)."""
    fd = os.dup(anchor_fd)
    for name in parts:
        nxt = open_dir(fd, name, create)
        os.close(fd)
        if nxt is None:
            return None
        fd = nxt
    return fd


def existing_state(dirfd, name, content, executable):
    """'new', 'same', 'perms' (same content, other owner or mode) or 'replace' for the destination `name` in `dirfd`; dies on a symlink or a non-file."""
    try:
        st = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
    except FileNotFoundError:
        return "new"
    if not stat.S_ISREG(st.st_mode):
        die(f"the destination {name!r} exists and is not a regular file (a symlink or directory is refused)")
    old, _ = read_regular(f"/proc/self/fd/{dirfd}/{name}")
    if old != content:
        return "replace"
    want = 0o755 if executable else 0o644
    return "same" if stat.S_IMODE(st.st_mode) == want and (ARGS.mode == "user" or st.st_uid == 0 and st.st_gid == 0) else "perms"


def write_file(dirfd, name, content, executable, state):
    """Install one file as the header says; returns the path-free description of what was done."""
    mode = 0o755 if executable else 0o644
    if state in ("same", "perms"):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dirfd)
        if state == "perms":
            if ARGS.mode == "root":
                os.fchown(fd, 0, 0)
            os.fchmod(fd, mode)
        os.close(fd)
        return state
    if state == "replace":
        os.link(name, f"{name}.before-{STAMP}", src_dir_fd=dirfd, dst_dir_fd=dirfd, follow_symlinks=False)
    tmp = f".{name}.new-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dirfd)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
            f.flush()
            if ARGS.mode == "root":
                os.fchown(f.fileno(), 0, 0)
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        os.rename(tmp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd)
    except BaseException:
        os.unlink(tmp, dir_fd=dirfd)
        raise
    return state


def selinux_enforcing():
    """Is SELinux in enforcing mode (so the new files need a label)?"""
    try:
        return Path("/sys/fs/selinux/enforce").read_text().strip() == "1"
    except OSError:
        return False


def main():
    global ARGS, STAMP
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--mode", choices=("root", "user"), required=True)
    p.add_argument("--stage", required=True)
    p.add_argument("--dest", required=True)
    p.add_argument("--anchor", help="the directory below which no symlink is followed (default: --dest)")
    p.add_argument("--sums-sha256")
    p.add_argument("--dry-run", action="store_true")
    ARGS = p.parse_args()
    STAMP = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    if ARGS.mode == "root" and not ARGS.dry_run and (os.geteuid() != 0 or not ARGS.sums_sha256):
        die("--mode root needs root and --sums-sha256 (run it through sudo, as the recipe prints)")

    dest, anchor = (os.path.abspath(a) for a in (ARGS.dest, ARGS.anchor or ARGS.dest))
    if os.path.commonpath([dest, anchor]) != anchor:
        die("--dest is not below --anchor")
    if not os.path.isdir(os.path.realpath(anchor)):
        die(f"{anchor} is not a directory")
    below = [c for c in os.path.relpath(dest, anchor).split("/") if c != "."]

    data = load_stage(ARGS.stage, ARGS.sums_sha256)
    anchor_fd = os.open(os.path.realpath(anchor), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)

    # plan, nothing written (a directory that does not exist yet only means every file below it is new)
    plan = {}
    for rel, (content, executable) in sorted(data.items()):
        parts = [*below, *rel.split("/")]
        dirfd = walk_dirs(anchor_fd, parts[:-1], create=False)
        plan[rel] = "new" if dirfd is None else existing_state(dirfd, parts[-1], content, executable)
        dirfd is not None and os.close(dirfd)
    counts = {s: sum(v == s for v in plan.values()) for s in ("new", "replace", "perms", "same")}
    total = sum(len(c) for c, _ in data.values())
    print(f"{dest}: {len(data)} files, {total / 1048576:.1f} MiB: {counts['new']} new, {counts['replace']} replaced, {counts['perms']} owner or mode fixed, {counts['same']} identical (skipped)")
    for rel, state in plan.items():
        if state in ("replace", "perms"):
            print(f"  {state}: {rel}")
    if ARGS.dry_run:
        print("dry run: nothing written")
        return

    touched = []
    for rel, (content, executable) in sorted(data.items()):
        parts = [*below, *rel.split("/")]
        dirfd = walk_dirs(anchor_fd, parts[:-1], create=True)
        state = write_file(dirfd, parts[-1], content, executable, existing_state(dirfd, parts[-1], content, executable))
        os.close(dirfd)
        if state in ("new", "replace", "perms"):
            touched.append(os.path.join(os.path.realpath(anchor), *parts))
    print(f"installed: {len(touched)} written, {len(data) - len(touched)} identical")

    # SELinux labels follow the directory they were created in; restorecon fixes a file that came from a differently labeled place
    if ARGS.mode == "root" and touched and selinux_enforcing():
        tool = next((t for t in RESTORECON if os.access(t, os.X_OK)), None)
        if tool is None:
            die("SELinux is enforcing but restorecon was not found: run restorecon on the installed files by hand")
        if subprocess.run([tool, "--", *touched]).returncode != 0:
            die("restorecon failed: the files are installed, label them by hand")


if __name__ == "__main__":
    main()
