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
import time
import tty

from . import bootstrap, changes, ui, vm, wheels, wire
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


def upload(sock, snapshot, packages=None, originals=None):
    if packages is not None:
        wheels.negotiate(sock)
    sock.sendall(struct.pack("!I", len(snapshot.entries)))
    for entry, blob in zip(snapshot.entries, snapshot.blobs(), strict=True):
        name = entry.path.encode()
        sock.sendall(struct.pack("!HI", len(name), len(blob)) + name)
        sock.sendall(blob)
        digest = hashlib.sha256(blob).digest()
        if originals is not None:
            originals[entry.path] = (digest.hex(), entry.executable)
        if wire.take(sock, 32) != digest:
            raise ConnectionError("Guest snapshot hash mismatch")
    if packages is not None:
        wheels.send(sock, *packages)
    tag, version = wire.receive(sock, (b"R", b"E"))
    if tag != b"R" or not version.startswith(VERSION.encode() + b" "):
        raise ConnectionError("Guest CLI preflight failed")
    return version


def configure(sock, profile, supported):
    if not (profile.bash or profile.bootstrap):
        return
    if not supported:
        raise RuntimeError("Install an updated Claude Code guest with 'blastdoor bootstrap' in the root shell.")
    start = time.monotonic()
    if any(op in ("script", "run") for op, _ in profile.bootstrap):
        ui.stage("Running", "guest bootstrap script")
    wire.send(sock, b"B", bootstrap.encode(profile.bash, profile.bootstrap))
    previous = sock.gettimeout()
    try:
        sock.settimeout(bootstrap.TIMEOUT + 5)
        tag, result = wire.receive(sock, (b"B", b"E"))
    finally:
        sock.settimeout(previous)
    if tag == b"E" or result:
        if tag == b"E" and re.fullmatch(rb"Bootstrap step [0-9]{1,2} [a-z0-9 -]{1,60}", result):
            raise RuntimeError(result.decode())
        raise RuntimeError("Guest bootstrap failed")
    count = sum(op not in ("uv", "native") for op, _ in profile.bootstrap)
    if count:
        ui.stage("Completed", f"{count} guest bootstrap step" + ("s" if count != 1 else ""), start)
    if profile.bash:
        ui.note("Claude may request Bash commands inside the VM.")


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


def tunnel(limit, unit):
    try:
        with vm.connect(unit, 4051, wire.TUNNEL) as guest:
            host, hello = tls_destination(guest)
            with outbound(host) as dest:
                dest.sendall(hello)
                wire.relay(guest, dest)
    except (OSError, ValueError, RuntimeError):
        pass  # Deny without logging frames or peer-provided strings.
    finally:
        limit.release()


class Screen:
    """Stream visible text and allowlisted TUI controls across arbitrary PTY frames."""
    # Allow erasing the display, never the terminal's saved scrollback (CSI 3 J).
    CSI = re.compile(r"(?:[0-9;:]*[ABCDEFGHKLMPSTXdfmsu]|[012]?J|\?(?:25|1049|2004)[hl])")

    def __init__(self):
        # Recognize raw 8-bit control bytes without mistaking UTF-8 continuations for them.
        self.decoder = codecs.getincrementaldecoder("utf-8")("surrogateescape")
        self.state = "text"
        self.string_escape = False
        self.params = ""

    def render(self, data):
        out = []
        for c in self.decoder.decode(data):
            if "\udc80" <= c <= "\udcff":
                c = chr(ord(c) - 0xdc00) if c <= "\udc9f" else "\ufffd"
            if c in "\x18\x1a":  # CAN or SUB cancels an incomplete sequence.
                self.state = "text"
                self.string_escape = False
                continue
            if self.state in ("osc", "string"):
                # Drop the entire title, clipboard, hyperlink or device payload.
                # ST can span frames. OSC also accepts BEL. Never buffer the payload.
                if (c == "\x9c" or (self.string_escape and c == "\\")
                        or (self.state == "osc" and c == "\x07")):
                    self.state = "text"
                self.string_escape = c == "\x1b"
                continue
            if c == "\x1b":
                self.state = "esc"
            elif c == "\x9d" or (self.state == "esc" and c == "]"):
                self.state = "osc"
            elif c in "\x90\x98\x9e\x9f" or (self.state == "esc" and c in "PX^_k"):
                self.state = "string"
            elif c == "\x9b" or (self.state == "esc" and c == "["):
                self.state = "csi"
                self.params = ""
            elif self.state == "csi":
                if "@" <= c <= "~":
                    sequence = self.params + c if self.params is not None else ""
                    if self.CSI.fullmatch(sequence):
                        out.append("\x1b[" + sequence)
                    self.state = "text"
                elif self.params is not None:
                    # Once invalid or too long, discard through the final byte.
                    self.params = self.params + c if len(self.params) < 61 and c in "0123456789;?:" else None
            elif self.state in ("esc", "intermediate"):
                self.state = "intermediate" if " " <= c <= "/" else "text"
            elif c.isprintable() or c in "\r\n\b\t":
                out.append(c)
        return "".join(out)


def dimensions():
    return struct.pack("!HH", *termios.tcgetwinsize(0))


def interactive(sock, model, on_ready, unit):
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
    terminal(sock, size, unit, on_ready)


def terminal(sock, size, unit=None, on_ready=lambda: None):
    # Shell connections never accept proxy requests and never carry a login.
    screen = Screen()
    limit = threading.BoundedSemaphore(12)
    saved = termios.tcgetattr(0)
    try:
        tty.setraw(0)
        on_ready()
        while True:
            ready, _, _ = select.select([0, sock], [], [], .5)
            if sock in ready:
                tag, data = wire.receive(sock, (b"O", b"N", b"E", b"X"))
                if tag == b"O":
                    sys.stdout.write(screen.render(data))
                    sys.stdout.flush()
                elif tag == b"N" and unit is not None:
                    if not limit.acquire(blocking=False):
                        raise ConnectionError("Claude relay concurrency limit reached")
                    threading.Thread(target=tunnel, args=(limit, unit), daemon=True).start()
                elif tag == b"X" and data == b"\0":
                    return
                else:
                    raise ConnectionError("Claude Code stopped with an error" if unit else "Guest shell ended unexpectedly")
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


def run(profile, snapshot, testing, report, ready=lambda: None, *, unit=SERVICE):
    packages = wheels.prepare(snapshot, profile.bootstrap) if "uv" in dict(profile.bootstrap) else None
    ui.stage("Starting", unit)
    with vm.slot(unit), vm.connect(unit, 4050, wire.HELLO) as sock:
        signal.alarm(profile.minutes * 60)
        try:
            originals = {} if profile.bash else None
            version = upload(sock, snapshot, packages, originals)
            configure(sock, profile, version.endswith(bootstrap.CAPABILITY))
            has_work = version.endswith(wire.ACCESS + bootstrap.CAPABILITY)
            with changes.enable(sock, profile, snapshot, unit, originals, has_work):
                if testing:
                    wire.send(sock, b"T")
                    if wire.receive(sock, (b"X", b"E")) != (b"X", b"\0"):
                        raise ConnectionError("Guest tool checks failed")
                    ui.done("Verified", f"snapshot and Claude Code {VERSION}")
                    ui.note("No login or relay used.")
                else:
                    # Pre-workspace guests predate the inline renderer setting.
                    generation = "workspace guest" if has_work else "legacy guest"
                    report(f"{profile.name} | Claude Code | {profile.model} | {profile.minutes} min | {generation}")
                    print("Claude Code receives your session and can share project text with Anthropic.", flush=True)
                    ui.note("Ctrl-] disconnects.")
                    interactive(sock, profile.model, ready, unit)
        finally:
            signal.alarm(0)
