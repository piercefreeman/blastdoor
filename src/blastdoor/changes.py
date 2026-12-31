"""Bind extra terminals and text patches to one live, host-selected snapshot."""
from contextlib import contextmanager
import hashlib
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import time

from . import ui, vm, wire
from .project import SAFE_ENV, excluded


def manifest(unit):
    return vm.state_path(unit).with_suffix(".work")


@contextmanager
def enable(sock, profile, snapshot, unit, originals, supported):
    if not profile.bash or not supported:
        if profile.bash:
            ui.note("Update the guest with blastdoor bootstrap for Bash attach and patch export.")
        yield
        return
    token = os.urandom(16)
    wire.send(sock, b"A", token)
    if wire.receive(sock, (b"A", b"E")) != (b"A", b""):
        raise RuntimeError("Could not prepare the guest working copy")
    # Runtime metadata only. No source bytes, host checkout path or login.
    metadata = dict(name=profile.name, token=token.hex(), scope=profile.scope,
                    originals=originals, skipped=snapshot.skipped, commit=snapshot.commit)
    path = manifest(unit)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as tmp:
        json.dump(metadata, tmp, ensure_ascii=False)
    os.replace(tmp.name, path)
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def metadata(session):
    if session.service.runtime != "claude-code":
        raise ValueError("Guest shells and patches require a Claude Code session with bash: true")
    try:
        fd = os.open(manifest(session.service.unit), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise RuntimeError("Start a new session with bash: true after updating the guest with blastdoor bootstrap") from None
    with os.fdopen(fd, "rb") as source:
        st = os.fstat(fd)
        if (st.st_uid != os.getuid() or not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077
                or st.st_size > 32 << 20):
            raise PermissionError("Unsafe session metadata")
        meta = json.load(source)
    if session.name != meta["name"]:
        raise RuntimeError("Session changed during attach")
    return meta


def validate(path, op, meta):
    parts = path.split("/")
    scope = meta["scope"]
    if (not path.isprintable() or any(c in path for c in ('\\', '"')) or len(parts) > 129
            or any(p in ("", ".", "..") or p.strip() != p or p.endswith(".") for p in parts)
            or excluded(path) or (scope != "." and path != scope and not path.startswith(scope + "/"))):
        raise ValueError("Unsafe or out-of-scope patch path")
    if op == b"A":
        protected = set(meta["skipped"]) | meta["originals"].keys()
        if any("/".join(parts[:i]) in protected for i in range(1, len(parts) + 1)):
            raise ValueError("New path overlaps the snapshot or an excluded entry")
    elif path not in meta["originals"]:
        raise ValueError("Unknown file in patch")


def file_diff(path, op, old, new, executable=False):
    # Anonymous files have fixed local descriptors. Guest paths are labels only.
    for data in (old, new):
        text = data.decode("utf-8")
        if any(not (c.isprintable() or c in "\n\t") for c in text.replace("\r\n", "\n")):
            raise ValueError(f"Only plain UTF-8 text can be exported ({path})")
        if data.count(b"\n") > 100000:
            raise ValueError("Too many lines in changed file")
    left, right = "a/" + path, "b/" + path
    header = f"diff --git {left} {right}\n"
    if op == b"A":
        header += "new file mode 100644\n"
        left = "/dev/null"
    elif op == b"D":
        header += "deleted file mode " + ("100755\n" if executable else "100644\n")
        right = "/dev/null"
    elif old == new:
        return b""
    with os.fdopen(os.memfd_create("base"), "wb") as a, os.fdopen(os.memfd_create("edit"), "wb") as b:
        a.write(old)
        b.write(new)
        a.flush()
        b.flush()
        result = subprocess.run(["/usr/bin/diff", "-U3", "--label", left, "--label", right,
                                 f"/proc/self/fd/{a.fileno()}", f"/proc/self/fd/{b.fileno()}"],
                                env=SAFE_ENV, cwd="/", stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=5, pass_fds=(a.fileno(), b.fileno()))
    if result.returncode not in (0, 1):
        raise RuntimeError("Failed to generate unified diff")
    return header.encode() + result.stdout


def receive(sock, meta):
    # Buffer the whole response so a failed check never produces a partial patch.
    seen = set()
    total = 0
    patch = bytearray()
    deadline = time.monotonic() + 30
    while True:
        if time.monotonic() >= deadline:
            raise TimeoutError("Patch transfer timed out")
        op, name = wire.receive(sock, (b"A", b"M", b"D", b"X", b"E"))
        if op == b"X" and not name:
            return bytes(patch)
        if op == b"E":
            raise ValueError("Guest refused export. Check for links, binary files, concurrent edits or size limits.")
        path = name.decode()
        if op == b"X" or not 0 < len(name) <= 1024 or path in seen or len(seen) >= wire.MAX_CHANGES:
            raise ValueError("Invalid or oversized change set")
        seen.add(path)
        validate(path, op, meta)
        pair = []
        for _ in range(2):
            size, = struct.unpack("!I", wire.take(sock, 4))
            total += size
            if size > wire.MAX_EDIT or total > wire.MAX_PATCH:
                raise ValueError("Patch exceeds the transfer limit")
            pair.append(wire.take(sock, size))
        old, new = pair
        if (op == b"A" and old) or (op == b"D" and new):
            raise ValueError("Invalid file change")
        digest, executable = meta["originals"].get(path, (None, False))
        if op != b"A" and hashlib.sha256(old).hexdigest() != digest:
            raise ValueError("Patch base differs from the uploaded snapshot")
        patch.extend(file_diff(path, op, old, new, executable))
        if len(patch) > wire.MAX_PATCH:
            raise ValueError("Patch exceeds the output limit")


def show(patch, export):
    if export or not sys.stdout.isatty():
        sys.stdout.buffer.write(patch)
        return
    if not patch:
        print("No changes.")
    for line in patch.decode().splitlines():
        tone = "bold" if line.startswith("diff --git ") else "dim" if line.startswith("@@") else None
        if line.startswith(("+", "-")):
            tone = "success" if line.startswith("+") else "error"
        print(ui.paint(line, tone) if tone else line)
