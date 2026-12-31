#!/usr/bin/python3 -ISB
"""In-guest checks. Never read credentials, resolve names or contact the Internet."""
from http.client import HTTPConnection
import os
import shutil
import socket
import ssl
import subprocess
import sys


def tools():
    # Resolve the same names users type in the terminal, including BusyBox symlinks.
    subprocess.run(["timeout", "3", "python3", "-ISB", "-c",
                    "import ast, json, sqlite3, ssl, urllib.request"], check=True, timeout=5)
    python = shutil.which("python")
    if not python or not os.path.samefile(python, shutil.which("python3")):
        raise RuntimeError("Python aliases disagree")
    commands = ["rg", "uv"] + [name for name in ("curl", "jq") if shutil.which(name)]
    for name in commands:
        subprocess.run([name, "--version"], stdout=subprocess.DEVNULL, timeout=3, check=True)
    if not ssl.create_default_context().get_ca_certs():
        raise RuntimeError("Missing TLS trust roots")
    print("OK  python, python3, TLS, timeout, " + ", ".join(commands))


def isolation():
    if not os.statvfs("/workspace").f_flag & os.ST_RDONLY:
        raise RuntimeError("Workspace is writable")
    print("OK  /workspace is read-only")
    if {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise RuntimeError("Expected only the loopback interface")
    print("OK  Only loopback is present")
    if "/opt/deps" in os.environ.get("PYTHONPATH", "").split(":"):
        flags = os.statvfs("/opt/deps").f_flag
        if not flags & os.ST_RDONLY or flags & os.ST_NOEXEC:
            raise RuntimeError("Dependency mount has unexpected permissions")
        print("OK  Dependencies are read-only and native extensions are loadable")
    # Send a CONNECT request directly to the guest proxy. No DNS or TLS is needed.
    proxy = HTTPConnection("127.0.0.1", 8585, timeout=3)
    try:
        proxy.request("CONNECT", "example.invalid:443")
        status = proxy.getresponse().status
    finally:
        proxy.close()
    if status != 403:
        raise RuntimeError(f"Unexpected proxy response {status}")
    print("OK  Guest proxy rejected example.invalid:443 (HTTP 403)")


if __name__ == "__main__":
    try:
        tools()
        if sys.argv[1:] != ["--tools-only"]:
            isolation()
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Check failed. {exc}")
