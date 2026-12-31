"""Native Claude Code controller. No API client or session-token parsing here."""
import codecs
import grp
import hashlib
import ipaddress
import os
from pathlib import Path
import pwd
import re
import select
import signal
import socket
import ssl
import stat
import struct
import sys
import termios
import threading
import tty

from . import vm, wire
from .image import SERVICE, VERSION


def login(home):
    # Fixed path, owner-only regular file. No profile-controlled secret paths.
    uid = os.getuid()
    directory = os.open(home / ".claude", os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        parent = os.fstat(directory)
        if parent.st_uid != uid or parent.st_mode & 0o002:
            raise PermissionError("Unsafe Claude configuration directory")
        # Ubuntu creates group-writable directories with a per-user private group.
        if parent.st_mode & 0o020:
            user = pwd.getpwuid(uid)
            group = grp.getgrgid(parent.st_gid)
            if (user.pw_gid != parent.st_gid or group.gr_name != user.pw_name or
                    set(group.gr_mem) - {user.pw_name} or
                    any(p.pw_gid == group.gr_gid and p.pw_uid != uid for p in pwd.getpwall())):
                raise PermissionError("Claude configuration group is not private")
        fd = os.open(".credentials.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, "rb", buffering=0) as f:
        meta = os.fstat(fd)
        if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != uid or meta.st_mode & 0o077
                or meta.st_nlink != 1 or not 1 <= meta.st_size <= wire.LIMIT):
            raise PermissionError("Expected a private, owner-only Claude login file up to 64 KiB")
        data = bytearray(meta.st_size)
        if f.readinto(data) != len(data) or f.read(1):
            raise ValueError("Claude login changed during read")
        return data


def upload(sock, snapshot):
    sock.sendall(struct.pack("!I", len(snapshot.entries)))
    for entry, blob in zip(snapshot.entries, snapshot.blobs(), strict=True):
        name = entry.path.encode()
        sock.sendall(struct.pack("!HI", len(name), len(blob)) + name)
        sock.sendall(blob)
        if wire.take(sock, 32) != hashlib.sha256(blob).digest():
            raise ConnectionError("Guest snapshot hash mismatch")
    tag, version = wire.receive(sock, (b"R", b"E"))
    if tag != b"R" or not version.startswith(VERSION.encode() + b" "):
        raise ConnectionError("Guest CLI preflight failed")


def tls_destination(sock):
    # Only route a bounded ClientHello naming an approved origin. OpenSSL parses
    # just the hello. No certificate, private key, TLS termination or plaintext.
    names = []
    def identify(_, name, context):
        if name:
            names.append(name.encode("ascii"))
        return ssl.ALERT_DESCRIPTION_ACCESS_DENIED
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.sni_callback = identify
    incoming = ssl.MemoryBIO()
    parser = ctx.wrap_bio(incoming, ssl.MemoryBIO(), server_side=True)
    buf = bytearray()
    while len(buf) < wire.LIMIT:
        chunk = sock.recv(min(8192, wire.LIMIT - len(buf)))
        if not chunk:
            break
        buf.extend(chunk)
        incoming.write(chunk)
        try:
            parser.do_handshake()
        except ssl.SSLWantReadError:
            continue
        except ssl.SSLError:
            if len(names) == 1 and names[0] in wire.TARGETS:
                return names[0].decode(), buf
        break
    raise ValueError("Unapproved TLS destination")


def outbound(host):
    if host.encode() not in wire.TARGETS:
        raise ValueError("Unknown destination")
    for family, kind, proto, _, addr in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(addr[0])
        if not ip.is_global or ip.is_multicast:
            continue
        dest = socket.socket(family, kind, proto)
        try:
            dest.settimeout(8)
            dest.connect(addr)
            return dest
        except OSError:
            dest.close()
    raise ConnectionError("No public route to approved endpoint")


def tunnel(limit):
    try:
        with vm.connect(SERVICE, 4051, wire.TUNNEL) as guest:
            host, hello = tls_destination(guest)
            with outbound(host) as dest:
                dest.sendall(hello)
                wire.relay(guest, dest)
    except (OSError, ValueError, RuntimeError):
        pass  # Deny without logging frames or peer-provided strings.
    finally:
        limit.release()


class Screen:
    """Pass visible text and basic TUI controls. Reject OSC, DCS and terminal queries."""
    def __init__(self):
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.escape = ""

    def render(self, data):
        out = []
        for c in self.decoder.decode(data):
            if c == "\x1b":
                self.escape = c
            elif self.escape:
                self.escape += c
                if self.escape == "\x1b[":
                    continue
                if len(self.escape) > 64 or c not in "0123456789;?:":
                    if re.fullmatch(r"\x1b\[(?:[0-9;:]*[ABCDEFGHJKLMPSTXdfmnsu]|\?(?:25|1049|2004)[hl])", self.escape) and c != "n":
                        out.append(self.escape)
                    self.escape = ""
            elif c.isprintable() or c in "\r\n\b\t":
                out.append(c)
        return "".join(out)


def dimensions():
    return struct.pack("!HH", *termios.tcgetwinsize(0))


def interactive(sock, model):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("Claude Code requires a terminal")
    wire.send(sock, b"M", model.encode())
    size = dimensions()
    wire.send(sock, b"W", size)
    try:
        data = login(Path(pwd.getpwuid(os.getuid()).pw_dir))
    except FileNotFoundError:
        raise RuntimeError("Claude login missing. Run claude auth login as your regular host user.") from None
    try:
        wire.send(sock, b"C", data)
    finally:
        data[:] = bytes(len(data))
    screen = Screen()
    limit = threading.BoundedSemaphore(12)
    saved = termios.tcgetattr(0)
    try:
        tty.setraw(0)
        while True:
            ready, _, _ = select.select([0, sock], [], [], .5)
            if sock in ready:
                tag, data = wire.receive(sock, (b"O", b"N", b"E", b"X"))
                if tag == b"O":
                    sys.stdout.write(screen.render(data))
                    sys.stdout.flush()
                elif tag == b"N":
                    if not limit.acquire(blocking=False):
                        raise ConnectionError("Claude relay concurrency limit reached")
                    threading.Thread(target=tunnel, args=(limit,), daemon=True).start()
                elif tag == b"X" and data == b"\0":
                    return
                else:
                    raise ConnectionError("Claude Code stopped with an error")
            if 0 in ready:
                data = os.read(0, 4096)
                if not data or b"\x1d" in data:  # Ctrl-] is always local.
                    return
                wire.send(sock, b"I", data)
            new = dimensions()
            if new != size:
                wire.send(sock, b"W", new)
                size = new
    finally:
        termios.tcsetattr(0, termios.TCSAFLUSH, saved)
        print("\x1b[?2004l\x1b[?1049l\x1b[?25h\x1b[0m", flush=True)


def run(profile, snapshot, testing, report):
    with vm.slot(SERVICE), vm.connect(SERVICE, 4050, wire.HELLO) as sock:
        signal.alarm(profile.minutes * 60)
        try:
            upload(sock, snapshot)
            if testing:
                wire.send(sock, b"T")
                if wire.receive(sock, (b"X",)) != (b"X", b"\0"):
                    raise ConnectionError("Unexpected guest exit")
                print(f"Verified snapshot and Claude Code {VERSION}. No login or relay used.")
            else:
                report(f"{profile.name} | Claude Code | {profile.model} | {profile.minutes} min")
                print("Claude Code receives your session and can share project text with Anthropic. Ctrl-] disconnects.", flush=True)
                interactive(sock, profile.model)
        finally:
            signal.alarm(0)
