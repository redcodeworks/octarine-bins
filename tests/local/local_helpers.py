"""Builders for tests/local: a fabricated octarine-bins image as a skopeo `dir:` directory, and small ELF files with a GLIBC version need."""

import gzip
import hashlib
import io
import json
import shutil
import struct
import tarfile


def elf(glibc, wide=True):
    """A minimal ELF file (64-bit or 32-bit) whose .gnu.version_r asks for the GLIBC versions in `glibc` (strings such as "2.34")."""
    names = b"\0libc.so.6\0" + b"".join(f"GLIBC_{v}".encode() + b"\0" for v in glibc)
    offsets, pos = [], len(b"\0libc.so.6\0")
    for v in glibc:
        offsets.append(pos)
        pos += len(f"GLIBC_{v}") + 1
    aux = b"".join(struct.pack("<IHHII", 0, 0, 2, off, 16 if i < len(glibc) - 1 else 0) for i, off in enumerate(offsets))
    verneed = struct.pack("<HHIII", 1, len(glibc), 1, 16, 0) + aux
    header = 64 if wide else 52
    shdr = 64 if wide else 40
    dynstr_off, verneed_off = header, header + len(names)
    shoff = verneed_off + len(verneed)

    def section(kind, off, size, link):
        """One section header."""
        if wide:
            return struct.pack("<IIQQQQIIQQ", 0, kind, 0, 0, off, size, link, 0, 1, 0)
        return struct.pack("<IIIIIIIIII", 0, kind, 0, 0, off, size, link, 0, 1, 0)

    sections = bytes(shdr) + section(3, dynstr_off, len(names), 0) + section(0x6FFFFFFE, verneed_off, len(verneed), 1)
    ident = b"\x7fELF" + bytes([2 if wide else 1, 1, 1, 0]) + bytes(8)
    if wide:
        head = ident + struct.pack("<HHIQQQIHHHHHH", 3, 62, 1, 0, 0, shoff, 0, 64, 0, 0, shdr, 3, 0)
    else:
        head = ident + struct.pack("<HHIIIIIHHHHHH", 3, 3, 1, 0, 0, shoff, 0, 52, 0, 0, shdr, 3, 0)
    return head + names + verneed + sections


def image(tmp, members, extra_files=()):
    """Write a one-layer image into tmp/imgdir (skopeo's dir: layout) and return the directory.

    `members` are (name, data or None, TarInfo fields) for the layer; the default is a regular file with mode 0644.
    """
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data, fields in members:
            info = tarfile.TarInfo(name)
            info.mode = 0o644
            for k, v in fields.items():
                setattr(info, k, v)
            info.size = len(data) if data is not None and info.isreg() else 0
            tf.addfile(info, io.BytesIO(data) if info.isreg() else None)
    layer = gzip.compress(buf.getvalue(), mtime=0)
    config = json.dumps({"config": {"Labels": {"org.opencontainers.image.version": "20260101-abcdef0", "org.opencontainers.image.revision": "abcdef0"}}}).encode()
    out = tmp / "imgdir"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    blobs = {}
    for data in (layer, config):
        digest = hashlib.sha256(data).hexdigest()
        (out / digest).write_bytes(data)
        blobs[len(blobs)] = digest
    manifest = {
        "schemaVersion": 2,
        "config": {"digest": f"sha256:{blobs[1]}"},
        "layers": [{"digest": f"sha256:{blobs[0]}", "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip"}],
    }
    (out / "manifest.json").write_text(json.dumps(manifest))
    return out


def good_members(extest_glibc=("2.17", "2.34")):
    """The members of a valid image: scx (one scheduler), extest (both libraries) and ghostty (binary, desktop file, D-Bus service, systemd unit), as octarine-os reads it."""
    exe = {"mode": 0o755}
    ghost = {
        "usr/bin/ghostty": (b"\x7fELF fake ghostty binary", exe),
        "usr/share/applications/com.mitchellh.ghostty.desktop": (b"[Desktop Entry]\nTryExec=/usr/bin/ghostty\nExec=/usr/bin/ghostty --gtk-single-instance=true\n", {}),
        "usr/share/dbus-1/services/com.mitchellh.ghostty.service": (b"[D-BUS Service]\nName=com.mitchellh.ghostty\nExec=/usr/bin/ghostty --gtk-single-instance=true\n", {}),
        "usr/lib/systemd/user/app-com.mitchellh.ghostty.service": (b"[Service]\nExecStart=/usr/bin/ghostty --launched-from=systemd\n", {}),
        "usr/share/ghostty/themes/Some Theme": (b"background = 000000\n", {}),
    }
    members = [
        ("COMPONENTS", b"scx\nextest\nghostty\n", {}),
        ("scx/bin/scx_rusty", b"\x7fELF fake scheduler", exe),
        ("extest/lib64/libextest.so", elf(extest_glibc), exe),
        ("extest/lib/libextest.so", elf(extest_glibc, wide=False), exe),
        ("ghostty/FILES", "".join(f"{n}\n" for n in sorted(ghost)).encode(), {}),
    ]
    for c in ("scx", "extest", "ghostty"):
        members += [(f"{c}/SOURCE", f"repository: https://example.invalid/{c}\ntag: v1\n".encode(), {}), (f"{c}/BUILDINFO", b"rustc: x\n", {}), (f"{c}/LICENSES/{c}-LICENSE", b"license\n", {})]
    members += [(f"ghostty/root/{n}", data, fields) for n, (data, fields) in ghost.items()]
    return members
