"""Build the separate native Claude Code guest. No dot-directories in the image."""
import gzip
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from . import vm
from .project import SAFE_ENV

VERSION = "2.1.358"
CLI_SHA = "b4867406bbf4053e627d466a46dde08b509962e4f0cd240deefc08ed440617d5"
SERVICE = "blastdoor-claude.service"
KIT = ("install.sh", SERVICE, "config.json", "initramfs.cpio.gz", "SHA256SUMS")


def populate(root):
    def put(name, source, mode=0o644):
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        dest.chmod(mode)
        return dest

    for directory in ("dev", "proc", "home/claude", "tmp", "workspace"):
        (root / directory).mkdir(parents=True)
    put("init", vm.HOST / "claude-init", 0o755)
    put("trusted/guest.py", vm.HOST / "native_guest.py")
    put("trusted/wire.py", Path(__file__).with_name("wire.py"))
    binary = put("usr/bin/claude", Path.home() / ".local/share/claude/versions" / VERSION, 0o755)
    if vm.digest(binary.read_bytes()) != CLI_SHA:
        raise ValueError("Unexpected Claude binary. Review and update the pinned release.")
    for tool in ("rg", "bash", "busybox"):
        put("bin/" + tool, "/usr/bin/" + tool, 0o755)
    put("usr/bin/python3.14", "/usr/bin/python3.14", 0o755)
    (root / "bin/sh").symlink_to("bash")
    for name in ("cat", "ls", "env", "uname", "which", "grep", "pwd", "stty", "sleep", "tty"):
        (root / "bin" / name).symlink_to("busybox")
    lib = "lib/x86_64-linux-gnu/"
    put("lib64/ld-linux-x86-64.so.2", "/lib64/ld-linux-x86-64.so.2", 0o755)
    for name in ("libc.so.6", "libdl.so.2", "libm.so.6", "libpthread.so.0", "librt.so.1",
                 "libexpat.so.1", "libzstd.so.1", "libz.so.1", "libtinfo.so.6", "libcrypto.so.3",
                 "libpcre2-8.so.0", "libgcc_s.so.1", "libstdc++.so.6"):
        put(lib + name, "/" + lib + name)
    stdlib = Path("/usr/lib/python3.14")
    for path in sorted(stdlib.rglob("*.py")):
        if not path.is_symlink() and path.name != "sitecustomize.py":
            put(path.relative_to("/"), path)
    for ext in ("termios", "_hashlib", "resource"):
        path, = (stdlib / "lib-dynload").glob(ext + ".*.so")
        put(path.relative_to("/"), path)
    for name in ("etc/ssl/certs/ca-certificates.crt", "usr/share/terminfo/x/xterm-256color"):
        put(name, "/" + name)
    for name, content in {
        "passwd": "root:x:0:0:root:/:/bin/sh\nclaude:x:65534:65534:Claude:/home/claude:/bin/bash\n",
        "group": "root:x:0:\nclaude:x:65534:\n",
        "hosts": "127.0.0.1 localhost\n",
        "nsswitch.conf": "hosts: files\npasswd: files\ngroup: files\n",
    }.items():
        (root / "etc" / name).write_text(content)
        (root / "etc" / name).chmod(0o644)
    # The builder uses umask 077. Runtime directories must be traversable by the guest UID.
    for path in sorted(root.rglob("*")):
        if not path.is_symlink() and path.is_dir():
            path.chmod(0o755)
        os.utime(path, (0, 0), follow_symlinks=False)


def prepare(out):
    if vm.digest(vm.KERNEL.read_bytes()) != vm.PIN:
        raise ValueError("Review changed kernel before building")
    out = Path(out).resolve()
    out.mkdir(mode=0o700)
    target = out / "initramfs.cpio.gz"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        populate(root)
        listing = b"".join(os.fsencode(p.relative_to(root)) + b"\0" for p in sorted(root.rglob("*")))
        with tempfile.TemporaryFile() as raw:
            subprocess.run(["cpio", "--null", "--quiet", "--reproducible", "--owner=0:0", "-o", "-H", "newc"],
                           input=listing, stdout=raw, cwd=root, env=SAFE_ENV, check=True)
            raw.seek(0)
            with gzip.GzipFile(str(target), "wb", compresslevel=1, mtime=0) as archive:
                shutil.copyfileobj(raw, archive, 1 << 20)
    cfg = json.loads((vm.HOST / "config.json").read_text())
    cfg["machine-config"].update(vcpu_count=2, mem_size_mib=4096)
    (out / "config.json").write_text(json.dumps(cfg, indent=2) + "\n")
    # Reuse the jailer and polkit restrictions with separate IDs, paths and unit.
    for src, dest in (("blastdoor.service", SERVICE), ("install.sh", "install.sh")):
        text = (vm.HOST / src).read_text().replace("blastdoor", "blastdoor-claude")
        text = text.replace("Blastdoor diskless read-only", "Blastdoor Claude Code")
        text = text.replace("MemoryMax=768M", "MemoryMax=5G").replace("CPUQuota=100%", "CPUQuota=200%")
        text = text.replace("Blastdoor installed", "Blastdoor Claude Code installed")
        (out / dest).write_text(text)
    hashes = f"{vm.PIN}  vmlinux\n"
    for name in ("config.json", target.name):
        hashes += f"{vm.digest((out / name).read_bytes())}  {name}\n"
    (out / "SHA256SUMS").write_text(hashes)
    checks = "".join(f"{vm.digest((out / name).read_bytes())}  {name}\n" for name in KIT)
    print(f"Prepared Claude Code {VERSION} in {out}. No project or login data included.")
    print("Admin kit digest:", vm.digest(checks.encode()))
