"""Blastdoor's dedicated systemd services and host-initiated vsock protocol."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import gzip
import hashlib
import os
from pathlib import Path
import pwd
import re
import select
import socket
import stat
import struct
import subprocess
import tempfile
import time

from . import ui
from .host import admin
from .project import SAFE_ENV

HOST = Path(__file__).with_name("host")
RUNTIME = Path(f"/run/user/{os.getuid()}")
KERNEL = Path("/var/lib/firecracker/example/vmlinux")
PIN = "a511a79233110a04fd1b5488cf9eb39730b19ac32048786b36ec2051574e21d0"
SYSTEM = Path("/etc/systemd/system")
U32 = struct.Struct("!I")
HELLO = b"BLASTDOOR1"


@dataclass(frozen=True)
class Service:
    """One admin-provisioned VM. Profile names never select system paths or unit names."""
    runtime: str
    number: int = 1

    def __post_init__(self):
        if self.runtime not in ("reader", "claude-code"):
            raise ValueError("Unknown runtime")
        if type(self.number) is not int or not 1 <= self.number <= 99:
            raise ValueError("Slot must be an integer from 1 to 99")

    @property
    def suffix(self):
        return "" if self.number == 1 else f"-{self.number}"

    @property
    def slot(self):
        # Preserve the original tmux socket and transition lock names.
        return ("reader" if self.runtime == "reader" else "claude") + self.suffix

    @property
    def unit(self):
        base = "blastdoor" if self.runtime == "reader" else "blastdoor-claude"
        return base + self.suffix + ".service"

    @property
    def state(self):
        return state_path(self.unit)


READER = Service("reader")
CLAUDE = Service("claude-code")
UNIT = READER.unit


def state_path(unit):
    return RUNTIME / unit.replace(".service", ".status")


def services():
    # Always check the original sockets, even during a host service upgrade.
    yield READER
    yield CLAUDE
    for path in sorted(SYSTEM.glob("blastdoor-*.service")):
        match = re.fullmatch(r"blastdoor(-claude)?-([2-9]|[1-9][0-9])\.service", path.name)
        if match and path.is_file() and not path.is_symlink():
            yield Service("claude-code" if match[1] else "reader", int(match[2]))


def digest(data):
    return hashlib.sha256(data).hexdigest()


def templates():
    return {name: (HOST / name).read_text() for name in ("install.sh", UNIT, "config.json")}


def finish_kit(out, service):
    """Use the same fixed jail and exact-unit grant for every service."""
    unit, files = admin.render(templates(), service.runtime == "claude-code", service.number)
    if unit != service.unit:
        raise ValueError("Inconsistent service name")
    return admin.finish(out, unit, files, PIN)


def prepare(out, install=False, number=1):
    service = Service("reader", number)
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
    names, checks = finish_kit(out, service)
    if install:
        sudo = ["/usr/bin/sudo", "--"]
        stage = subprocess.check_output(sudo + ["mktemp", "-d", "/root/blastdoor.XXXXXXXX"], env=SAFE_ENV).decode().strip()
        ui.note(f"Admin staging directory  {stage}")
        subprocess.run(sudo + ["install", "-m", "0600", *(out / n for n in names), stage],
                       env=SAFE_ENV, check=True)
        subprocess.run(sudo + ["/bin/bash", "-ec",
                       'cd "$1"; sha256sum --strict -c -; exec /bin/bash ./install.sh "$2"',
                       "_", stage, pwd.getpwuid(os.getuid()).pw_name], input=checks.encode(), env=SAFE_ENV, check=True)
        subprocess.run(sudo + ["unlink", stage + "/vmlinux"], env=SAFE_ENV, check=True)
    return admin.kit_digest(checks)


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
    summary = f"{info['SubState']}  (result {info.get('Result', '-')})"
    if info.get("ActiveState") == "active":
        summary += (f"  {quantity('MemoryCurrent', 2**20, ' MiB')} RAM"
                    f"  {quantity('CPUUsageNSec', 1e9, 's')} CPU  {info.get('TasksCurrent', '-')} tasks")
    if info.get("ActiveEnterTimestamp"):
        summary += f"\n  Started {info['ActiveEnterTimestamp']}"
    return summary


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
    # Hold a separate lifetime lock for each service.
    runtime = RUNTIME
    st = runtime.stat()
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise PermissionError("Expected a private login runtime directory")
    with (runtime / (unit.removesuffix(".service") + ".lock")).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f"{unit} is already running. See blastdoor ls or status.") from None
        info = status(unit)
        if info.get("LoadState") != "loaded" and unit.startswith("blastdoor-claude"):
            raise RuntimeError(f"Install {unit} from the separate Claude Code kit first")
        if info.get("LoadState") != "loaded":
            raise RuntimeError(summary(info))
        if info.get("ActiveState") not in ("inactive", "failed"):
            raise RuntimeError("VM already active. Inspect it with blastdoor status")
        state = state_path(unit)
        state.unlink(missing_ok=True)
        state.with_suffix(".work").unlink(missing_ok=True)
        try:
            system("start", unit=unit)
            yield
        finally:
            system("stop", unit=unit)
            state.unlink(missing_ok=True)


@contextmanager
def session(snapshot, unit=UNIT):
    with slot(unit), connect(unit) as sock:
        reader = Reader(sock, snapshot)
        yield reader
        try:
            sock.sendall(U32.pack(0xffffffff))
        except OSError:
            pass
