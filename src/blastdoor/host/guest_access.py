"""One host-requested terminal or change set, under the guest application UID."""
import errno
import hashlib
import os
from pathlib import Path
import pty
import select
import shutil
import signal
import socket
import stat
import struct
import sys
import termios

if not __package__:
    sys.path.insert(0, "/trusted")
    import wire
else:
    from blastdoor import wire

BASE = Path("/workspace")
WORK = Path("/work")
CACHE_DIRS = {".pytest_cache", ".mypy_cache", ".ruff_cache", "__pycache__", ".venv"}


def prepare(env, module, base=BASE, work=WORK, deps=Path("/opt/deps")):
    if not os.statvfs(work).f_flag & os.ST_NOEXEC or any(work.iterdir()):
        raise ValueError("Expected a fresh noexec work directory")
    # Copy contents without carrying over the read-only modes of the snapshot.
    shutil.copytree(base, work, copy_function=shutil.copyfile, dirs_exist_ok=True)
    work.chmod(0o700)
    link = ""
    if module:
        # Import edited Python sources alongside the single sealed extension.
        binary, = (p for p in (deps / module).glob("*.so") if p.name.split(".", 1)[0] == module)
        link = f"{module}/{binary.name}"
        (work / link).symlink_to(binary)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(work), env.get("PYTHONPATH")]))
    os.chdir(work)
    return link


def shell(conn):
    _, size = wire.receive(conn, (b"W",))
    size = struct.unpack("!HH", size)
    pid, fd = pty.fork()
    if not pid:
        termios.tcsetwinsize(0, size)
        os.execve("/bin/bash", ["bash", "--noprofile", "--norc", "-i"],
                  dict(os.environ, HISTFILE="/dev/null", PS1=r"guest \w \$ "))
    conn.settimeout(15)
    try:
        while True:
            ready, _, _ = select.select([conn, fd], [], [])
            if conn in ready:
                tag, data = wire.receive(conn, (b"W", b"I"))
                if tag == b"W":
                    termios.tcsetwinsize(fd, struct.unpack("!HH", data))
                else:
                    while data:
                        data = data[os.write(fd, data):]
            if fd in ready:
                try:
                    data = os.read(fd, 16384)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
                if not data:
                    break
                wire.send(conn, b"O", data)
        wire.send(conn, b"X", b"\0")
    finally:
        os.close(fd)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        os.waitpid(pid, 0)


def fail(exc):
    raise exc


def changes(base, work, link):
    originals = {str(p.relative_to(base)) for p in base.rglob("*") if p.is_file()}
    count = 0
    for root, dirs, files, parent in os.fwalk(work, onerror=fail, follow_symlinks=False):
        relative = Path(root).relative_to(work)
        count += len(dirs) + len(files)
        if count > 20000 or len(relative.parts) > 128:
            raise ValueError("Too many work entries")
        for name in dirs[:]:
            if not stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                raise ValueError("Directory link")
            if name in CACHE_DIRS and not (base / relative / name).exists():
                dirs.remove(name)
        for name in files:
            rel = str(relative / name)
            if rel == link and stat.S_ISLNK(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                if os.readlink(name, dir_fd=parent) == "/opt/deps/" + link:
                    continue
                raise ValueError("Changed extension link")
            fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
            with os.fdopen(fd, "rb", buffering=0) as source:
                meta = os.fstat(fd)
                if not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                    raise ValueError("Only regular files may be exported")
                exists = rel in originals
                if exists:
                    originals.remove(rel)
                    original = base / rel
                    if original.stat().st_size == meta.st_size:
                        with original.open("rb") as old:
                            if hashlib.file_digest(source, "sha256").digest() == hashlib.file_digest(old, "sha256").digest():
                                continue
                        source.seek(0)
                if meta.st_size > wire.MAX_EDIT:
                    raise ValueError("Edited file too large")
                data = source.read(wire.MAX_EDIT + 1)
                if len(data) != meta.st_size or os.fstat(fd).st_mtime_ns != meta.st_mtime_ns:
                    raise ValueError("File changed during export")
                yield b"M" if exists else b"A", rel, data
    for rel in sorted(originals):
        yield b"D", rel, b""


def send_changes(conn, link, base=BASE, work=WORK):
    total = 0
    for number, (op, path, new) in enumerate(changes(base, work, link), 1):
        if number > wire.MAX_CHANGES:
            raise ValueError("Too many changes")
        wire.send(conn, op, path.encode())
        if op != b"A" and (base / path).stat().st_size > wire.MAX_EDIT:
            raise ValueError("Original too large")
        old = b"" if op == b"A" else (base / path).read_bytes()
        for data in (old, new):
            total += len(data)
            if total > wire.MAX_PATCH or b"\0" in data:
                raise ValueError("Export exceeds text limits")
            conn.sendall(struct.pack("!I", len(data)) + data)
    wire.send(conn, b"X")


def serve(conn, token, link):
    conn.settimeout(10)
    wire.send(conn, b"H", token)
    tag, request = wire.receive(conn, (b"S", b"D"))
    if request:
        raise ValueError("Unexpected request data")
    if tag == b"S":
        shell(conn)
    else:
        signal.alarm(20)
        send_changes(conn, link)


if __name__ == "__main__":
    if os.geteuid() != 65534 or os.getegid() != 65534:
        sys.exit(1)
    with socket.socket(fileno=int(sys.argv[1])) as conn:
        conn.set_inheritable(False)
        try:
            conn.sendall(wire.ACCESS)
            serve(conn, bytes.fromhex(sys.argv[2]), sys.argv[3])
        except (OSError, ValueError, struct.error):
            wire.send(conn, b"E")
