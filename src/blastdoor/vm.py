"""Blastdoor's fixed, single-slot systemd service and host-initiated vsock protocol."""
from contextlib import contextmanager
import fcntl
import gzip
import hashlib
import os
from pathlib import Path
import pwd
import select
import shutil
import socket
import stat
import struct
import subprocess
import tempfile
import time

from .project import SAFE_ENV

HOST = Path(__file__).with_name("host")
RUNTIME = Path(f"/run/user/{os.getuid()}")
KERNEL = Path("/var/lib/firecracker/example/vmlinux")
PIN = "a511a79233110a04fd1b5488cf9eb39730b19ac32048786b36ec2051574e21d0"
UNIT = "blastdoor.service"
SOCK = "/run/blastdoor/bridge/guest.sock"
U32 = struct.Struct("!I")
HELLO = b"BLASTDOOR1"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def prepare(out, install=False):
    out = Path(out).resolve()
    if digest(KERNEL.read_bytes()) != PIN:
        raise ValueError("Host kernel differs from the reviewed pin")
    out.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory() as work:
        init = Path(work) / "init"
        subprocess.run(["gcc", "-Wall", "-Wextra", "-Werror", "-O2", "-static-pie",
                        "-fstack-protector-strong", "-D_FORTIFY_SOURCE=3", "-s",
                        "-Wl,-z,relro,-z,now,-z,noexecstack", HOST / "guest.c", "-o", init],
                       check=True, env=SAFE_ENV)
        init.chmod(0o700)
        os.utime(init, (0, 0))
        archive = subprocess.check_output(["cpio", "--quiet", "--reproducible", "--owner=0:0",
                                           "-o", "-H", "newc"], cwd=work, input=b"init\n", env=SAFE_ENV)
    (out / "initramfs.cpio.gz").write_bytes(gzip.compress(archive, mtime=0))
    for name in ("config.json", "blastdoor.service", "install.sh"):
        shutil.copyfile(HOST / name, out / name)
    hashes = f"{PIN}  vmlinux\n"
    for name in ("config.json", "initramfs.cpio.gz"):
        hashes += f"{digest((out / name).read_bytes())}  {name}\n"
    (out / "SHA256SUMS").write_text(hashes)
    print(f"Prepared trusted host inputs in {out}. No project files or keys included.")
    if install:
        # Pin every staged file before invoking the reviewed installer as root.
        names = ["config.json", "blastdoor.service", "install.sh", "initramfs.cpio.gz", "SHA256SUMS"]
        checks = "".join(f"{digest((out / n).read_bytes())}  {n}\n" for n in names)
        sudo = ["/usr/bin/sudo", "--"]
        stage = subprocess.check_output(sudo + ["mktemp", "-d", "/root/blastdoor.XXXXXXXX"], env=SAFE_ENV).decode().strip()
        print(f"Admin staging directory: {stage}", flush=True)
        subprocess.run(sudo + ["install", "-m", "0600", *(out / n for n in names), stage],
                       env=SAFE_ENV, check=True)
        subprocess.run(sudo + ["/bin/bash", "-ec",
                       'cd "$1"; sha256sum --strict -c -; exec /bin/bash ./install.sh "$2"',
                       "_", stage, pwd.getpwuid(os.getuid()).pw_name], input=checks.encode(), env=SAFE_ENV, check=True)
        subprocess.run(sudo + ["unlink", stage + "/vmlinux"], env=SAFE_ENV, check=True)


def system(*args, unit=UNIT):
    return subprocess.check_output(["systemctl", "--system", "--no-pager", "--no-ask-password",
                                    *args, unit], env=SAFE_ENV, timeout=20, text=True)


def status(unit=UNIT):
    return dict(line.split("=", 1) for line in system(
        "show", "--property=LoadState,ActiveState,SubState,Result,MemoryCurrent,TasksCurrent,CPUUsageNSec,ActiveEnterTimestamp", unit=unit
    ).splitlines() if "=" in line)


def summary(info):
    def quantity(field, divisor, suffix):
        v = info.get(field, "")
        return f"{int(v)/divisor:.1f}{suffix}" if v.isdecimal() else "-"
    if info.get("LoadState") != "loaded":
        return "Blastdoor service unavailable. Run blastdoor setup --install on the KVM host."
    return (f"{info['ActiveState']}/{info['SubState']} | RAM {quantity('MemoryCurrent', 2**20, ' MiB')} | "
            f"CPU {quantity('CPUUsageNSec', 1e9, 's')} | tasks {info.get('TasksCurrent', '-')} | "
            f"result {info.get('Result', '-')} | started {info.get('ActiveEnterTimestamp') or '-'}")


def exact(sock, count):
    buf = bytearray()
    deadline = time.monotonic() + 15
    while len(buf) < count:
        if time.monotonic() > deadline:
            raise TimeoutError("Guest read timed out")
        block = sock.recv(min(count - len(buf), 65536))
        if not block:
            raise ConnectionError("Guest disconnected")
        buf.extend(block)
    return bytes(buf)


def connect(unit=UNIT, port=4050, hello=HELLO):
    slot = unit.removesuffix(".service")
    deadline = time.monotonic() + 20
    while True:
        sock = socket.socket(socket.AF_UNIX)
        try:
            sock.settimeout(3)
            sock.connect(f"/run/{slot}/bridge/guest.sock")
            _, peer, _ = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
            if peer != pwd.getpwnam("fc-" + slot).pw_uid:
                raise RuntimeError("Unexpected socket owner")
            sock.sendall(f"CONNECT {port}\n".encode())
            reply = b""
            while not reply.endswith(b"\n") and len(reply) < 32:
                reply += exact(sock, 1)
            if not reply.startswith(b"OK ") or not reply[3:-1].isdigit() or exact(sock, len(hello)) != hello:
                raise ConnectionError("Guest handshake failed")
            sock.settimeout(15)
            return sock
        except (RuntimeError, KeyError):
            sock.close()
            raise RuntimeError("Could not authenticate the Firecracker peer") from None
        except OSError as e:
            sock.close()
            if time.monotonic() >= deadline:
                raise ConnectionError(f"Guest not ready. Inspect journalctl -u {unit}") from e
            time.sleep(.2)


class Reader:
    def __init__(self, sock, snapshot):
        self.sock = sock
        self.entries = snapshot.entries
        self.hashes = []
        sock.sendall(U32.pack(len(self.entries)))
        for blob in snapshot.blobs():
            self.hashes.append(digest(blob))
            sock.sendall(U32.pack(len(blob)) + blob)
        if len(self.hashes) != len(self.entries) or exact(sock, 5) != b"READY":
            raise ConnectionError("Guest rejected snapshot")

    def wait_input(self, terminal):
        # The protocol never sends unsolicited frames. EOF also wakes select.
        ready, _, _ = select.select([terminal, self.sock], [], [])
        if self.sock in ready:
            raise ConnectionError("VM stopped or sent unexpected data")

    def read(self, index):
        if not 0 <= index < len(self.entries):
            raise ValueError("Unknown file")
        self.sock.sendall(U32.pack(index))
        size = self.entries[index].size
        if exact(self.sock, 4) != U32.pack(size):
            raise ConnectionError("Guest size mismatch")
        data = exact(self.sock, size)
        if digest(data) != self.hashes[index]:
            raise ConnectionError("Guest content mismatch")
        return data


@contextmanager
def slot(unit):
    # Only the local account has permission to use this single guest slot.
    runtime = RUNTIME
    st = runtime.stat()
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise PermissionError("Expected a private login runtime directory")
    with (runtime / "blastdoor.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another Blastdoor session is running") from None
        info = status(unit)
        if info.get("LoadState") != "loaded" and unit != UNIT:
            raise RuntimeError(f"Install {unit} from the separate Claude Code kit first")
        if info.get("LoadState") != "loaded":
            raise RuntimeError(summary(info))
        if info.get("ActiveState") not in ("inactive", "failed"):
            raise RuntimeError("VM already active. Inspect it with blastdoor status")
        try:
            system("start", unit=unit)
            yield
        finally:
            system("stop", unit=unit)


@contextmanager
def session(snapshot):
    with slot(UNIT), connect() as sock:
        reader = Reader(sock, snapshot)
        yield reader
        try:
            sock.sendall(U32.pack(0xffffffff))
        except OSError:
            pass
