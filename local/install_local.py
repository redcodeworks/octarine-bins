#!/usr/bin/env python3
"""Install the published octarine-bins image (scx, Ghostty, extest) on a host: `just install-local`.

    python3 -I local/install_local.py [--dry-run] [--prefix /usr/local] [--image REF] [--extest-dir DIR] [component ...]

Steps: resolve the image reference to a digest (skopeo) and use only that digest from then on; `cosign verify --key cosign.pub` on
`<image>@<digest>` (the form CI uses; fail closed); `skopeo copy` of the digest into a temporary directory; unpack the layer with a
safe extractor (no root); build a stage per destination; print the plan; then install. scx and Ghostty go to `<prefix>` with ONE `sudo`
call of local/install_files.py (the command is printed and confirmed first); extest is a user-level install of libextest.so into
`--extest-dir` (default ~/.local/lib/extest, the shared HOME is what a Steam container sees), no sudo. `--dry-run` writes nothing outside
its temporary directory and never calls sudo. Standard library only; needs skopeo and cosign on the host (`brew install cosign`).
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
COSIGN_PUB = HERE.parent / "cosign.pub"
INSTALL_FILES = HERE / "install_files.py"
DEFAULT_IMAGE = "ghcr.io/redcodeworks/octarine-bins:latest"
COMPONENTS = ("scx", "ghostty", "extest")
GLIBC_LIMIT = (2, 34)  # the newest glibc symbol version the Steam runtime container is known to load
MAX_BYTES = 4 << 30
DESKTOP_EXE = "/usr/bin/ghostty"
# the files that name the absolute path of the executable (-Dinstalled-exe-path), by their place under the prefix
EXE_FILES = {
    "desktop file": re.compile(r"share/applications/[^/]+\.desktop"),
    "D-Bus service": re.compile(r"share/dbus-1/services/[^/]+\.service"),
    "systemd user unit": re.compile(r"lib/systemd/user/[^/]+\.service"),
}


def die(message):
    """Print the reason and exit 1; nothing has been installed when this is called before the install step."""
    print(f"error: {message}", file=sys.stderr)
    sys.exit(1)


def sha256_file(path):
    """The hex sha256 of a file, read in chunks."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def run(cmd, attempts=1, capture=True, what=None):
    """Run a command (argument list); retried `attempts` times on a nonzero exit (network tools only); returns stdout, dies with its stderr."""
    for n in range(1, attempts + 1):
        proc = subprocess.run(cmd, capture_output=capture, text=True)
        if proc.returncode == 0:
            return proc.stdout
        if n < attempts:
            time.sleep(float(os.environ.get("RETRY_DELAY", "5")) * n)
    die(f"{what or cmd[0]} failed: {(proc.stderr or '').strip()[-800:]}")


def resolve(image):
    """(repository, digest) of the image reference: the digest is given, or the sha256 of the manifest the registry returns for the tag."""
    ref = image.removeprefix("docker://")
    if "@" in ref:
        repo, digest = ref.split("@", 1)
    else:
        repo = re.sub(r":[^/:@]+$", "", ref)
        digest = "sha256:" + hashlib.sha256(run(["skopeo", "inspect", "--raw", f"docker://{ref}"], 3, what="skopeo inspect").encode()).hexdigest()
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest) or not repo:
        die(f"not an image reference with a sha256 digest: {image}")
    return repo, digest


def unpack_layer(layer, dest):
    """Extract a layer tar into `dest` safely, or die: no absolute path, `..`, device, hardlink, setuid bit or symlink that points out; returns the file count."""
    root = Path(dest)
    total = count = 0
    with tarfile.open(layer, "r:*") as tf:
        for m in tf:
            if m.name.startswith("/"):
                die(f"the image has an absolute path: {m.name}")
            parts = [p for p in m.name.split("/") if p not in ("", ".")]
            if ".." in parts or any("\0" in p for p in parts):
                die(f"the image has an unsafe path: {m.name!r}")
            if not parts:
                continue
            if m.mode & 0o7000:
                die(f"the image has a setuid, setgid or sticky bit: {m.name}")
            target = root.joinpath(*parts)
            # a parent that is a symlink would write outside the stage
            for parent in [*target.parents][: len(parts)]:
                if parent.is_symlink():
                    die(f"{m.name} passes through a symlink")
            target.parent.mkdir(parents=True, exist_ok=True)
            if m.isdir():
                target.mkdir(exist_ok=True)
            elif m.isreg():
                total += m.size
                if total > MAX_BYTES or os.path.lexists(target):
                    die(f"the image is too large or names {m.name} twice")
                with open(target, "wb") as out:
                    shutil.copyfileobj(tf.extractfile(m), out)
                target.chmod(0o755 if m.mode & 0o111 else 0o644)
            elif m.issym():
                resolved = os.path.normpath(os.path.join(os.path.dirname("/".join(parts)), m.linkname))
                if m.linkname.startswith("/") or resolved.startswith("..") or os.path.lexists(target):
                    die(f"the image has a symlink that points out of it: {m.name} -> {m.linkname}")
                os.symlink(m.linkname, target)
            else:
                die(f"the image has a hardlink, device or other special file: {m.name}")
            count += 1
    return count


def fetch_and_unpack(repo, digest, work):
    """skopeo copy of repo@digest, a check that the manifest is that digest and the layers match, then the safe unpack into work/rootfs; returns (rootfs, labels)."""
    img = work / "img"
    run(["skopeo", "copy", f"docker://{repo}@{digest}", f"dir:{img}"], 3, what="skopeo copy")
    manifest_file = img / "manifest.json"
    if "sha256:" + sha256_file(manifest_file) != digest:
        die("the copied manifest is not the verified digest (an image index, or a conversion): refusing")
    manifest = json.loads(manifest_file.read_text())
    if "layers" not in manifest:
        die("the manifest has no layers")

    def blob(d):
        """The file of a blob digest in the dir: transport, checked against its digest."""
        hexd = d.removeprefix("sha256:")
        path = next((p for p in (img / hexd, img / f"{hexd}.tar") if p.exists()), None)
        if path is None or sha256_file(path) != hexd:
            die(f"blob {d} is missing or does not match its digest")
        return path

    rootfs = work / "rootfs"
    rootfs.mkdir()
    for layer in manifest["layers"]:
        unpack_layer(blob(layer["digest"]), rootfs)
    labels = json.loads(blob(manifest["config"]["digest"]).read_text()).get("config", {}).get("Labels") or {}
    return rootfs, labels


def glibc_ceiling(path):
    """The highest GLIBC_x.y version an ELF file needs as a tuple, (0,) when it needs none, None when it cannot be read (no section headers); pure Python (.gnu.version_r)."""
    data = Path(path).read_bytes()
    if data[:4] != b"\x7fELF" or data[4] not in (1, 2) or data[5] != 1:
        return None
    wide = data[4] == 2
    shoff, shentsize, shnum = struct.unpack_from("<Q10xHH", data, 0x28) if wide else struct.unpack_from("<I10xHH", data, 0x20)
    if not shoff or not shnum:
        return None
    layout = "<IIQQQQII" if wide else "<IIIIIIII"
    sections = [struct.unpack_from(layout, data, shoff + i * shentsize) for i in range(shnum)]
    verneed = [s for s in sections if s[1] == 0x6FFFFFFE]
    if not verneed:
        return (0,)
    _, _, _, _, offset, size, link, _ = verneed[0]
    str_off = sections[link][4]
    versions = []
    pos = offset
    while pos < offset + size:
        _, cnt, _, aux, nxt = struct.unpack_from("<HHIII", data, pos)
        apos = pos + aux
        for _ in range(cnt):
            _, _, _, name, anext = struct.unpack_from("<IHHII", data, apos)
            end = data.index(b"\0", str_off + name)
            text = data[str_off + name : end].decode()
            if m := re.fullmatch(r"GLIBC_(\d+(?:\.\d+)*)", text):
                versions.append(tuple(int(x) for x in m[1].split(".")))
            apos += anext
        if not nxt:
            break
        pos += nxt
    return max(versions, default=(0,))


def version_text(v):
    """'2.34' for (2, 34); 'unknown' for None."""
    return "unknown" if v is None else ".".join(map(str, v))


def add(files, rel, src):
    """Register stage file `rel` (path below the destination) with the source file `src`; dies when two components want the same path."""
    if rel in files:
        die(f"two components install {rel}")
    files[rel] = src


def stage_components(rootfs, wanted):
    """The files to install, by destination: ({path below prefix: source file}, {path below the extest dir: source file}); dies on a layout problem."""
    listed = (rootfs / "COMPONENTS").read_text().split() if (rootfs / "COMPONENTS").is_file() else die("COMPONENTS is missing: not an octarine-bins image")
    for c in wanted:
        if c not in listed or not (rootfs / c).is_dir():
            die(f"component {c} is not in this image (it has: {' '.join(listed)})")
    root, user = {}, {}
    for c in wanted:
        cdir = rootfs / c
        for f in ("SOURCE", "BUILDINFO"):
            (cdir / f).is_file() or die(f"{c}/{f} is missing")
        if c == "scx":
            bins = sorted(p for p in (cdir / "bin").iterdir())
            bins or die("scx/bin is empty")
            for p in bins:
                p.is_file() and not p.is_symlink() or die(f"scx/bin/{p.name} is not a regular file")
                add(root, f"bin/{p.name}", p)
        elif c == "ghostty":
            names = (cdir / "FILES").read_text().splitlines()
            for n in names:
                n.startswith("usr/") or die(f"ghostty FILES entry outside usr/: {n}")
                src = cdir / "root" / n
                src.is_file() and not src.is_symlink() or die(f"ghostty FILES entry {n} is not a regular file in the image (symlinks are refused)")
                add(root, n.removeprefix("usr/"), src)
            "bin/ghostty" in root or die("ghostty FILES lacks usr/bin/ghostty")
        else:
            for lib in ("lib64", "lib"):
                p = cdir / lib / "libextest.so"
                p.is_file() and not p.is_symlink() or die(f"extest/{lib}/libextest.so is missing")
                add(user, f"{lib}/libextest.so", p)
        if c != "extest":
            for lic in sorted((cdir / "LICENSES").iterdir()) if (cdir / "LICENSES").is_dir() else []:
                lic.is_file() and add(root, f"share/licenses/octarine-bins/{c}/{lic.name}", lic)
            add(root, f"share/licenses/octarine-bins/{c}/SOURCE", cdir / "SOURCE")
    return root, user


def write_stage(files, stage, prefix, rewrite):
    """Write `files` into stage/files with FILES and SHA256SUMS; `rewrite` turns the executable's /usr path into the prefix path; returns the sha256 of SHA256SUMS."""
    new_exe = f"{prefix}/bin/ghostty"
    rewritten = {k: 0 for k in EXE_FILES}
    sums = []
    for rel, src in sorted(files.items()):
        data = src.read_bytes()
        kind = next((k for k, rx in EXE_FILES.items() if rx.fullmatch(rel)), None)
        if rewrite and kind and DESKTOP_EXE.encode() in data:
            data = data.replace(DESKTOP_EXE.encode(), new_exe.encode())
            rewritten[kind] += 1
        # nothing may still name the /usr path in a text file (the binary is ELF and is skipped; the new path may contain the old as a suffix)
        if rewrite and not (data.startswith(b"\x7fELF") or b"\0" in data[:8192]) and DESKTOP_EXE.encode() in data.replace(new_exe.encode(), b""):
            die(f"{rel} still names {DESKTOP_EXE} and is not one of the files that are rewritten")
        out = stage / "files" / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(data)
        out.chmod(0o755 if src.stat().st_mode & 0o111 else 0o644)
        sums.append(f"{hashlib.sha256(data).hexdigest()}  {rel}")
    if rewrite:
        if sum(rewritten.values()) == 0:
            die(f"none of the ghostty files named {DESKTOP_EXE}: the image changed, update the rewrite")
        for k, n in rewritten.items():
            n or print(f"warning: no {k} named {DESKTOP_EXE} in this image", file=sys.stderr)
        if "bin/ghostty" in files and sha256_file(stage / "files/bin/ghostty") != sha256_file(files["bin/ghostty"]):
            die("the staged ghostty binary differs from the image's")
    (stage / "FILES").write_text("".join(f"{r}\n" for r in sorted(files)))
    sums_file = stage / "SHA256SUMS"
    sums_file.write_text("".join(f"{s}\n" for s in sums))
    return sha256_file(sums_file)


def ask(question, default):
    """Ask a yes/no question on the terminal; the default answers an empty line or end of input."""
    try:
        answer = input(f"{question} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    except EOFError:
        answer = ""
    return default if not answer else answer.startswith("y")


def parse(argv):
    """The command line, validated."""
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--dry-run", action="store_true", help="verify, unpack and print the plan; write nothing, no sudo")
    p.add_argument("--prefix", default="/usr/local")
    p.add_argument("--image", default=DEFAULT_IMAGE)
    p.add_argument("--extest-dir", default=str(Path.home() / ".local/lib/extest"))
    p.add_argument("components", nargs="*", metavar="component", help=f"{' '.join(COMPONENTS)} (default: all)")
    a = p.parse_args(argv)
    bad = [c for c in a.components if c not in COMPONENTS]
    bad and die(f"unknown component {bad[0]} (known: {' '.join(COMPONENTS)})")
    if not re.fullmatch(r"/[A-Za-z0-9._+-]+(/[A-Za-z0-9._+-]+)*", a.prefix) or a.prefix in ("/usr", "/etc", "/bin", "/lib", "/var", "/boot", "/sys", "/proc"):
        die(f"unsuitable --prefix {a.prefix!r} (an absolute path such as /usr/local; /usr itself is read-only on an ostree system)")
    a.extest_dir = os.path.abspath(a.extest_dir)
    # the home directory as the user wrote it, or resolved (/home is a symlink on an ostree system)
    homes = [h for h in (os.path.abspath(Path.home()), os.path.realpath(Path.home())) if a.extest_dir != h and os.path.commonpath([a.extest_dir, h]) == h]
    homes or die(f"--extest-dir must be below your home directory: a Steam container sees the shared HOME, not the host's /usr/local")
    a.home = homes[0]
    a.components = a.components or list(COMPONENTS)
    return a


def main(argv=None):
    """Run the whole flow; returns the exit status."""
    a = parse(argv)
    for tool, hint in (("skopeo", "install skopeo"), ("cosign", "brew install cosign (verification is never skipped)")):
        shutil.which(tool) or die(f"{tool} is not installed: {hint}")
    repo, digest = resolve(a.image)
    print(f"image {repo}@{digest}")
    run(["cosign", "verify", "--key", str(COSIGN_PUB), f"{repo}@{digest}"], what="cosign verify (the signature is NOT verified, nothing is installed)")
    print(f"signature verified with {COSIGN_PUB.name}")

    work = Path(tempfile.mkdtemp(prefix="octarine-bins-"))
    try:
        rootfs, labels = fetch_and_unpack(repo, digest, work)
        print(f"version {labels.get('org.opencontainers.image.version', 'unknown')}, revision {labels.get('org.opencontainers.image.revision', 'unknown')}")
        wanted = [c for c in COMPONENTS if c in a.components]
        root, user = stage_components(rootfs, wanted)
        for c in wanted:
            print(f"[{c}]\n" + "".join(f"  {line}\n" for line in (rootfs / c / "SOURCE").read_text().splitlines()))
        found = [glibc_ceiling(p) for p in user.values()]
        ceiling = None if None in found else max(found, default=(0,))
        if user:
            print(f"extest: highest GLIBC symbol version needed: {version_text(ceiling)} (the Steam runtime container loads up to {version_text(GLIBC_LIMIT)})")
        too_new = bool(user) and (ceiling is None or ceiling > GLIBC_LIMIT)

        parts = []
        if root:
            sums = write_stage(root, work / "root", a.prefix, rewrite="ghostty" in wanted)
            parts.append(("root", work / "root", a.prefix, a.prefix, sums))
        if user:
            sums = write_stage(user, work / "user", a.extest_dir, rewrite=False)
            parts.append(("user", work / "user", a.extest_dir, a.home, sums))
        for mode, stage, dest, anchor, sums in parts:
            cmd = [sys.executable, "-I", str(INSTALL_FILES), "--mode", mode, "--stage", str(stage), "--dest", dest, "--anchor", anchor, "--dry-run"]
            subprocess.run(cmd).returncode == 0 or die(f"the {mode} plan failed (see above)")
        if a.dry_run:
            print("dry run: nothing installed")
            return 0

        dbus_dir_missing = not Path(a.prefix, "share/dbus-1/services").is_dir()
        done = []
        for mode, stage, dest, anchor, sums in parts:
            cmd = ["/usr/bin/python3", "-I", str(INSTALL_FILES), "--mode", mode, "--stage", str(stage), "--dest", dest, "--anchor", anchor]
            if mode == "root":
                cmd = ["sudo", *cmd, "--sums-sha256", sums]
                print("\nThe root part runs exactly this command:\n  " + " ".join(cmd))
                go = ask("Run it?", False)
            else:
                if too_new:
                    print(f"warning: Steam's pressure-vessel runtime may not load this library: ceiling {version_text(ceiling)} > {version_text(GLIBC_LIMIT)}", file=sys.stderr)
                go = ask(f"Install extest into {dest}?", not too_new)
            if not go:
                print(f"skipped the {mode} part")
                continue
            if mode == "user":
                cmd[0] = sys.executable
            if subprocess.run(cmd).returncode != 0:
                die(f"the {mode} install failed (see above; files written before the failure keep a .before-<time> backup)")
            done.append(mode)
        if "root" in done and "ghostty" in wanted and dbus_dir_missing:
            print("\nA D-Bus service directory is new: reload the session bus configuration or log in again:\n  busctl --user call org.freedesktop.DBus /org/freedesktop/DBus org.freedesktop.DBus ReloadConfig")
        if "root" in done and "scx" in wanted:
            print("\nNo scx scheduler was started or enabled: your own scx units manage that.")
        if "user" in done:
            print(f"\nextest: LD_PRELOAD={a.extest_dir}/lib64/libextest.so (and lib/ for 32-bit processes)")
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
