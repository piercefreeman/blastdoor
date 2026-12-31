"""Normal-user side of host bootstrap. The administrator approves host code separately."""
from contextlib import redirect_stdout
import os
from pathlib import Path
import pwd
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time

from . import image, ui, vm
from .host import admin
from .project import SAFE_ENV


def builder(service, output=None):
    with tempfile.TemporaryDirectory(prefix="blastdoor-build-") as tmp:
        out = Path(tmp) / "kit"
        with redirect_stdout(sys.stderr if output else sys.stdout):
            if service.runtime == "reader":
                digest = vm.prepare(out, number=service.number)
            else:
                digest = image.prepare(out, service.number)
        if output:
            with (out / "initramfs.cpio.gz").open("rb") as source:
                size = os.fstat(source.fileno()).st_size
                output.write(size.to_bytes(8, "big") + bytes.fromhex(digest))
                shutil.copyfileobj(source, output, 1 << 20)
        return digest


def helper(user):
    # No guest files, paths from a profile, or user-controlled Python imports at runtime.
    binding = (user.pw_name, user.pw_uid, vm.PIN, vm.templates())
    source = (vm.HOST / "admin.py").read_text()
    if source.count("BINDING = None") != 1:
        raise ValueError("Unexpected installer format")
    return source.replace("BINDING = None", "BINDING = " + ascii(binding)).encode()


def save_helper(data, user):
    directory = Path(user.pw_dir) / ".local/share/blastdoor"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / "admin.py"
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
        tmp.write(data)
    os.replace(tmp.name, target)
    return target


def approved(data):
    try:
        st = admin.ADMIN.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022:
        raise PermissionError(f"Unsafe administrator command at {admin.ADMIN}")
    installed = admin.ADMIN.read_bytes()
    if not installed.startswith(b"#!/usr/bin/python3 -ISB\n# Blastdoor host installer\n"):
        raise FileExistsError(f"Unrelated program at {admin.ADMIN}. Refusing to overwrite it.")
    return installed == data and stat.S_IMODE(st.st_mode) == 0o744


def activation(path, digest):
    # Verify the root-owned copy before placing it on PATH. Never execute the source path.
    return ('(t=$(mktemp /root/blastdoor.XXXXXXXX) && '
            f'install -m 600 {shlex.quote(str(path))} "$t" && '
            f'echo "{digest}  $t" | sha256sum -c - && '
            f'install -m 744 "$t" {shlex.quote(str(admin.ADMIN))} && unlink "$t")')


def run(args):
    service = vm.Service("reader" if args.reader else "claude-code", args.slot)
    if args.emit:
        if sys.stdout.isatty():
            raise ValueError("The internal build stream requires a pipe")
        builder(service, sys.stdout.buffer)
        return 0
    if args.check:
        start = time.monotonic()
        ui.progress("Building", service.unit)
        digest = builder(service)
        guest = "reader" if args.reader else f"Claude Code {image.VERSION}"
        ui.done("Verified", f"{guest} guest", start)
        ui.note(f"SHA256  {digest}")
        ui.note("Host services unchanged. No project or login data included.")
        return 0
    user = pwd.getpwuid(os.getuid())
    data = helper(user)
    flags = (["--reader"] if args.reader else []) + (["--slot", str(args.slot)] if args.slot != 1 else [])
    command = [str(admin.ADMIN), "bootstrap", *flags]
    if not approved(data):
        path = save_helper(data, user)
        install = activation(path, vm.digest(data))
        if args.sudo:
            subprocess.run(["/usr/bin/sudo", "--", "/bin/bash", "-c", install], env=SAFE_ENV, check=True)
        else:
            print(ui.paint("One-time setup", "bold"), " Review the helper, then run this in the root shell.")
            ui.command(install)
            print()
    if args.sudo:
        subprocess.run(["/usr/bin/sudo", "--", *command], env=SAFE_ENV, check=True)
    else:
        print(ui.paint("Root shell", "bold"), f" Build and install {service.unit}")
        ui.command(shlex.join(["blastdoor", "bootstrap", *flags]))
    return 0
