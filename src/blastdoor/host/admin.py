#!/usr/bin/python3 -ISB
# Blastdoor host installer
"""Standalone, root-owned Blastdoor installer. Uses only the system standard library."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import signal
import stat
import subprocess
import sys
import tempfile
import time

# Replaced when packaging this file. Only an administrator can approve new host inputs.
BINDING = None
ADMIN = Path("/usr/local/sbin/blastdoor")
ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
MAX_IMAGE = 512 << 20


# Shared with the user CLI. Keep these primitives here so the installed root
# command never needs to load modules from a user's Python environment.
def paint(text, tone, stream=None):
    stream = sys.stdout if stream is None else stream
    if "NO_COLOR" in os.environ or os.environ.get("TERM") == "dumb" or not stream.isatty():
        return text
    codes = {"bold": "1", "dim": "2", "success": "1;32", "command": "36",
             "warning": "1;33", "error": "1;31"}
    return f"\033[{codes[tone]}m{text}\033[0m"


def done(verb, message, start=None):
    timing = ""
    if start is not None:
        seconds = time.monotonic() - start
        duration = f"{seconds:.2f}s" if seconds >= 1 else f"{seconds * 1000:.0f}ms"
        timing = paint(f" in {duration}", "dim")
    print(paint(verb, "success"), message + timing, flush=True)


def error(message):
    print(paint("error:", "error", sys.stderr), message, file=sys.stderr)


def render(templates, claude, number):
    if type(number) is not int or not 1 <= number <= 99:
        raise ValueError("Slot must be an integer from 1 to 99")
    base = "blastdoor-claude" if claude else "blastdoor"
    if number != 1:
        base += f"-{number}"
    files = {}
    for src, dest in (("blastdoor.service", base + ".service"), ("install.sh", "install.sh")):
        text = templates[src].replace("blastdoor", base)
        if claude:
            text = text.replace("Blastdoor diskless read-only", "Blastdoor Claude Code")
            text = text.replace("MemoryMax=768M", "MemoryMax=5G").replace("CPUQuota=100%", "CPUQuota=200%")
            text = text.replace("Blastdoor installed", "Blastdoor Claude Code installed")
        files[dest] = text.encode()
    config = templates["config.json"]
    if claude:
        cfg = json.loads(config)
        cfg["machine-config"].update(vcpu_count=2, mem_size_mib=4096)
        config = json.dumps(cfg, indent=2) + "\n"
    files["config.json"] = config.encode()
    return base + ".service", files


def checksum(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def finish(stage, unit, files, kernel):
    for name, data in files.items():
        (stage / name).write_bytes(data)
    checks = f"{kernel}  vmlinux\n"
    for name in ("config.json", "initramfs.cpio.gz"):
        checks += f"{checksum(stage / name)}  {name}\n"
    (stage / "SHA256SUMS").write_text(checks)
    names = ("install.sh", unit, "config.json", "initramfs.cpio.gz", "SHA256SUMS")
    manifest = "".join(f"{checksum(stage / name)}  {name}\n" for name in names)
    return names, manifest


def kit_digest(manifest):
    return hashlib.sha256(manifest.encode()).hexdigest()


def receive(stream, stage, unit, files, kernel):
    # The builder sends one opaque initramfs and the expected five-file digest.
    # It cannot choose a host path, supply an executable host file or set the kernel pin.
    header = stream.read(40)
    size = int.from_bytes(header[:8], "big")
    if len(header) != 40 or not 0 < size <= MAX_IMAGE:
        raise ValueError("Invalid guest image header")
    with (stage / "initramfs.cpio.gz").open("xb") as target:
        while size:
            data = stream.read(min(size, 1 << 20))
            if not data:
                raise ValueError("Truncated guest image")
            target.write(data)
            size -= len(data)
    if stream.read(1):
        raise ValueError("Unexpected data after guest image")
    _, manifest = finish(stage, unit, files, kernel)
    if kit_digest(manifest) != header[8:].hex():
        raise ValueError("Kit digest mismatch. Run blastdoor bootstrap as the regular user to check the approved host templates.")
    return kit_digest(manifest)


def build(user, reader, number, stage, unit, files, kernel):
    home = Path(user.pw_dir)
    command = [str(home / ".local/bin/blastdoor"), "bootstrap", "--emit", "--slot", str(number)]
    if reader:
        command.append("--reader")
    env = ENV | {"HOME": str(home), "USER": user.pw_name, "LOGNAME": user.pw_name}
    # No pass-through terminal, root environment, supplementary groups or open descriptors.
    with subprocess.Popen(
        command, cwd="/", env=env, user=user.pw_uid, group=user.pw_gid, extra_groups=[],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
        umask=0o077,
    ) as child:
        try:
            signal.alarm(180)
            digest = receive(child.stdout, stage, unit, files, kernel)
            if child.wait() != 0:
                raise RuntimeError("Guest build failed")
            return digest
        except BaseException:
            child.kill()
            flags = (" --reader" if reader else "") + (f" --slot {number}" if number != 1 else "")
            print(f"To diagnose the build, run blastdoor bootstrap --check{flags} as {user.pw_name}.",
                  file=sys.stderr)
            raise
        finally:
            signal.alarm(0)


def timeout(*_):
    raise TimeoutError("Guest build timed out")


def bootstrap(binding, reader, number):
    name, uid, kernel, templates = binding
    user = pwd.getpwnam(name)
    if user.pw_uid != uid or uid < 1000 or user.pw_gid == 0 or not Path(user.pw_dir).is_absolute():
        raise ValueError("The approved build account has changed")
    unit, files = render(templates, not reader, number)
    with open("/run/blastdoor-bootstrap.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = subprocess.check_output(
            ["systemctl", "--system", "show", "--property=ActiveState", "--value", unit], env=ENV, text=True
        ).strip()
        if state not in ("inactive", "failed"):
            raise RuntimeError(f"{unit} is {state or 'unavailable'}. End the session before upgrading.")
        start = time.monotonic()
        print(paint("Building", "dim"), unit, paint(f"as {name}", "dim"), flush=True)
        with tempfile.TemporaryDirectory(prefix="blastdoor.", dir="/root") as tmp:
            stage = Path(tmp)
            digest = build(user, reader, number, stage, unit, files, kernel)
            done("Verified", "guest image and host templates", start)
            print(paint(f"  SHA256  {digest}", "dim"), flush=True)
            start = time.monotonic()
            # Collapse the installer's successful checksum lines. Keep stderr
            # live and replay the individual check results if installation fails.
            try:
                subprocess.run(["/bin/bash", "./install.sh", name], cwd=stage, env=ENV,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True)
            except subprocess.CalledProcessError as exc:
                if exc.stdout:
                    print(exc.stdout.decode(errors="replace"), end="", file=sys.stderr)
                raise
            done("Installed", f"{unit} for {name}", start)
            print(paint("  No VM started.", "dim"))


def main():
    parser = argparse.ArgumentParser(prog="blastdoor", usage="%(prog)s bootstrap [--reader] [--slot SLOT]",
                                     description="Build, verify and install a guest without starting a VM.")
    parser.add_argument("action", choices=("bootstrap",), help=argparse.SUPPRESS)
    parser.add_argument("--reader", action="store_true", help="install the reader (default Claude Code)")
    parser.add_argument("--slot", type=int, default=1, help="host service number, 1 to 99 (default 1)")
    args = parser.parse_args()
    os.umask(0o077)
    meta = Path(__file__).lstat()
    if (BINDING is None or os.geteuid() != 0 or meta.st_uid != 0 or
            not stat.S_ISREG(meta.st_mode) or meta.st_mode & 0o022):
        parser.error("Use the verified root-owned Blastdoor installer")
    signal.signal(signal.SIGALRM, timeout)
    try:
        bootstrap(BINDING, args.reader, args.slot)
    except BlockingIOError:
        error("Another installation is in progress.")
        sys.exit(1)
    except (KeyError, OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        error(str(exc))
        sys.exit(1)


if __name__ == "__main__":
    main()
