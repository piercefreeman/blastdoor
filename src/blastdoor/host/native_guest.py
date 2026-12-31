"""Only executed in the dedicated guest. No project actions run during setup."""
import errno
import hashlib
import os
from pathlib import Path
import pty
import re
import resource
import select
import socket
import struct
import subprocess
import sys
import termios
import threading

if __name__ == "__main__":
    sys.path.insert(0, "/trusted")
    import wire
else:
    from blastdoor import wire

HOME = Path("/home/claude")
WORK = Path("/workspace")
PROXY = "http://127.0.0.1:8585"
ENV = {"PATH": "/usr/bin:/bin", "HOME": str(HOME), "USER": "claude", "LOGNAME": "claude",
       "TERM": "xterm-256color", "SHELL": "/bin/bash", "LANG": "C.UTF-8",
       "HTTPS_PROXY": PROXY, "HTTP_PROXY": PROXY, "NO_PROXY": "localhost,127.0.0.1",
       "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
       "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1",
       "SSL_CERT_FILE": "/etc/ssl/certs/ca-certificates.crt"}
COMMAND = ["/usr/bin/claude", "--restricted", "--tools", "Read,Glob,Grep",
           "--setting-sources", "user", "--strict-mcp-config", "--no-chrome",
           "--permission-mode", "default"]


def require(condition):
    if not condition:
        raise ValueError("Guest validation failed")


def listener(port):
    sock = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    sock.bind((socket.VMADDR_CID_ANY, port))
    sock.listen(8)
    sock.settimeout(30)
    return sock


def accept(server):
    conn, (cid, _) = server.accept()
    require(cid == socket.VMADDR_CID_HOST)
    conn.settimeout(30)
    return conn


def ingest(conn, root):
    # Fresh, root-owned tmpfs. No links, devices, path traversal or client modes.
    count, = struct.unpack("!I", wire.take(conn, 4))
    require(0 < count <= 10000)
    total = 0
    for _ in range(count):
        length, size = struct.unpack("!HI", wire.take(conn, 6))
        total += size
        require(0 < length <= 1024 and total <= 64 << 20)
        name = wire.take(conn, length).decode()
        require(name.isprintable() and all(p not in ("", ".", "..") for p in name.split("/")))
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as f:
            while size:
                chunk = wire.take(conn, min(size, wire.LIMIT))
                f.write(chunk)
                size -= len(chunk)
        path.chmod(0o444)
        with path.open("rb") as f:
            conn.sendall(hashlib.file_digest(f, "sha256").digest())


def store(home, data):
    try:
        require(0 < len(data) <= wire.LIMIT)
        folder = home / ".claude"
        folder.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(folder / ".credentials.json", os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    finally:
        data[:] = bytes(len(data))


def connect_request(client):
    raw = bytearray()
    while len(raw) < 8192 and not raw.endswith(b"\r\n\r\n"):
        raw += wire.take(client, 1)
    require(raw.endswith(b"\r\n\r\n"))
    line = raw.split(b"\r\n", 1)[0]
    require(any(line == b"CONNECT " + host + b":443 HTTP/1." + ver
                for host in wire.TARGETS for ver in (b"0", b"1")))


def bridge(client, upstream):
    with client, upstream:
        try:
            wire.relay(client, upstream)
        except OSError:
            pass


def proxy(server, gateway, control):
    client, _ = server.accept()
    client.settimeout(5)
    try:
        connect_request(client)
    except (OSError, ValueError):
        with client:
            try:
                client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            except OSError:
                pass
        return
    wire.send(control, b"N")
    tunnel = accept(gateway)
    tunnel.sendall(wire.TUNNEL)
    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    threading.Thread(target=bridge, args=(client, tunnel), daemon=True).start()


def launch(control, gateway, model, size):
    local = socket.socket()
    local.bind(("127.0.0.1", 8585))
    local.listen(16)
    pid, fd = pty.fork()
    if not pid:
        termios.tcsetwinsize(0, size)
        os.execve(COMMAND[0], [*COMMAND, "--model", model], ENV)
    while True:
        ready, _, _ = select.select([fd, control, local], [], [])
        if control in ready:
            tag, data = wire.receive(control, (b"I", b"W"))
            if tag == b"W":
                termios.tcsetwinsize(fd, struct.unpack("!HH", data))
            else:
                while data:
                    data = data[os.write(fd, data):]
        if fd in ready:
            try:
                block = os.read(fd, 16384)
            except OSError as e:
                if e.errno != errno.EIO:
                    raise
                break
            if not block:
                break
            wire.send(control, b"O", block)
        if local in ready:
            proxy(local, gateway, control)
    _, result = os.waitpid(pid, 0)
    wire.send(control, b"X", bytes([int(result != 0)]))


def run(conn):
    os.umask(0o022)
    ingest(conn, WORK)
    subprocess.run(["/bin/busybox", "mount", "-o", "remount,ro,nodev,nosuid,noexec", "tmpfs", WORK], check=True)
    require(os.statvfs(WORK).f_flag & os.ST_RDONLY)
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_NPROC, (256, 256))
    os.setgroups([])
    os.setresgid(65534, 65534, 65534)
    os.setresuid(65534, 65534, 65534)
    os.chdir(WORK)
    # Run the CLI as the final user before requesting any credential.
    master, slave = pty.openpty()
    os.close(master)
    os.close(slave)
    version = subprocess.check_output([*COMMAND, "--version"], env=ENV, timeout=15)
    require(version.startswith(b"2.1.358 "))
    wire.send(conn, b"R", version[:64])
    action, model = wire.receive(conn, (b"T", b"M"))
    if action == b"T":
        wire.send(conn, b"X", b"\x00")
        return
    require(re.fullmatch(rb"claude-[a-z0-9.-]{1,80}", model))
    with listener(4051) as gateway:
        _, size = wire.receive(conn, (b"W",))
        _, credentials = wire.receive(conn, (b"C",))
        store(HOME, credentials)
        launch(conn, gateway, model.decode(), struct.unpack("!HH", size))


if __name__ == "__main__":
    with listener(4050) as server, accept(server) as conn:
        conn.sendall(wire.HELLO)
        try:
            run(conn)
        except Exception:
            wire.send(conn, b"E")
            raise SystemExit(1)
