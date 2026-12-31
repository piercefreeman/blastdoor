"""Build the separate native Claude Code guest. No dot-directories in the image."""
import gzip
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

from . import vm
from .host import admin
from .project import SAFE_ENV

VERSION = "2.1.358"
CLI_SHA = "b4867406bbf4053e627d466a46dde08b509962e4f0cd240deefc08ed440617d5"
SERVICE = vm.CLAUDE.unit

# BusyBox already supplies these applets. Give common shell commands their usual names.
APPLETS = """
awk base64 basename cat chmod cmp cp cut date df diff dirname du echo env expr false
find fold free grep head hexdump hostname id less ln ls md5sum mkdir mktemp mv nproc od paste
printf ps pwd readlink realpath rm rmdir sed seq sha1sum sha256sum sha512sum sleep sort
stat strings stty tail tee test time timeout touch tr true tty uname uniq wc which whoami xargs xxd
""".split()
EXTENSIONS = """
_asyncio _bz2 _ctypes _decimal _hashlib _hmac _interpreters _lzma _multiprocessing _posixshmem _queue _sqlite3 _ssl _uuid
_zoneinfo _zstd mmap readline resource termios
""".split()
LIBRARIES = """
libc.so.6 libdl.so.2 libm.so.6 libpthread.so.0 librt.so.1 libexpat.so.1 libzstd.so.1
libz.so.1 libtinfo.so.6 libcrypto.so.3 libssl.so.3 libpcre2-8.so.0 libgcc_s.so.1
libstdc++.so.6 libreadline.so.8 libbz2.so.1.0 liblzma.so.5 libsqlite3.so.0 libuuid.so.1
libjq.so.1 libonig.so.5 libcurl.so.4 libnghttp2.so.14 libidn2.so.0 librtmp.so.1
libldap.so.2 liblber.so.2 libssh2.so.1 libpsl.so.5 libgssapi_krb5.so.2 libbrotlidec.so.1
libunistring.so.5 libgnutls.so.30 libhogweed.so.6 libnettle.so.8 libgmp.so.10 libsasl2.so.2
libkrb5.so.3 libk5crypto.so.3 libcom_err.so.2 libkrb5support.so.0 libbrotlicommon.so.1
libp11-kit.so.0 libtasn1.so.6 libkeyutils.so.1 libresolv.so.2 libffi.so.8
""".split()


def populate(root):
    def put(name, source, mode=0o644):
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest)
        dest.chmod(mode)
        return dest

    for directory in ("dev", "proc", "home/claude", "tmp", "workspace", "work", "opt/deps"):
        (root / directory).mkdir(parents=True)
    put("init", vm.HOST / "claude-init", 0o755)
    put("trusted/guest.py", vm.HOST / "native_guest.py")
    put("trusted/guest_access.py", vm.HOST / "guest_access.py")
    put("trusted/guest_deps.py", vm.HOST / "guest_deps.py")
    put("usr/bin/uv", "/usr/local/bin/uv", 0o755)
    for name in ("pip", "pip3"):
        path = root / "usr/bin" / name
        path.write_text('#!/bin/bash\nexec /usr/bin/python3 -m pip "$@"\n')
        path.chmod(0o755)
    for module in ("wire.py", "bootstrap.py"):
        put("trusted/" + module, Path(__file__).with_name(module))
    binary = put("usr/bin/claude", Path.home() / ".local/share/claude/versions" / VERSION, 0o755)
    if vm.digest(binary.read_bytes()) != CLI_SHA:
        raise ValueError("Unexpected Claude binary. Review and update the pinned release.")
    put("usr/bin/blastdoor-check", vm.HOST / "guest_check.py", 0o755)
    for tool in ("curl", "jq"):
        put("opt/packages/" + tool, "/usr/bin/" + tool, 0o755)
    wheel, = Path("/usr/share/python-wheels").glob("pip-*-py3-none-any.whl")
    put("opt/packages/pip.whl", wheel)
    for tool in ("rg", "bash", "busybox"):
        put("bin/" + tool, "/usr/bin/" + tool, 0o755)
    python = Path("/usr/bin/python3").resolve(strict=True)
    if python.name != "python3.14":
        raise ValueError("The guest requires the Python 3.14 standard library")
    put("usr/bin/" + python.name, python, 0o755)
    for name in ("python", "python3"):
        (root / "usr/bin" / name).symlink_to(python.name)
    (root / "bin/sh").symlink_to("bash")
    present = subprocess.check_output(["/usr/bin/busybox", "--list"], env=SAFE_ENV, text=True)
    missing = set(APPLETS) - set(present.split())
    if missing:
        raise ValueError(f"Missing BusyBox applets: {', '.join(sorted(missing))}")
    for name in APPLETS:
        (root / "bin" / name).symlink_to("busybox")
    lib = "lib/x86_64-linux-gnu/"
    put("lib64/ld-linux-x86-64.so.2", "/lib64/ld-linux-x86-64.so.2", 0o755)
    for name in LIBRARIES:
        put(lib + name, "/" + lib + name)
    stdlib = Path("/usr/lib/python3.14")
    for path in sorted(stdlib.rglob("*.py")):
        if not path.is_symlink() and path.name != "sitecustomize.py":
            put(path.relative_to("/"), path)
    for ext in EXTENSIONS:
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


def prepare(out, number=1):
    service = vm.Service("claude-code", number)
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
    _, checks = vm.finish_kit(out, service)
    return admin.kit_digest(checks)
