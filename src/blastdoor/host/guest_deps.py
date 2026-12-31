"""Offline wheel installer. Called with dropped privileges and no project environment."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

TARGET = Path("/opt/deps")
INBOX = Path("/tmp/locked-wheels")


def install(target, inbox, uv, python):
    files = sorted(inbox.glob("*.whl"))
    if not files:
        return
    subprocess.run([uv, "--offline", "--no-config", "--no-cache", "--no-python-downloads",
                    "pip", "install", "--no-index", "--no-deps", "--only-binary", ":all:",
                    "--python", python, "--target", target, *files], cwd="/", check=True, timeout=40)


def overlay(target, workspace, module):
    # Keep only the binary extension from a mixed Python/Rust distribution.
    # Resolve its Python package and data files from the selected Git snapshot.
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", module):
        raise ValueError("Invalid module")
    source = workspace / module
    package = target / module
    if not (source / "__init__.py").is_file() or not package.is_dir() or package.is_symlink():
        raise ValueError("Missing snapshot package or native wheel")
    extension, = (p for p in package.glob("*.so") if p.name.split(".", 1)[0] == module)
    if not extension.is_file() or extension.is_symlink():
        raise ValueError("Expected one native extension")
    temporary = target / ".extension"
    extension.rename(temporary)
    shutil.rmtree(package)
    package.mkdir()
    temporary.rename(package / extension.name)
    for path in source.iterdir():
        (package / path.name).symlink_to(path)


if __name__ == "__main__":
    if os.geteuid() != 65534 or os.getegid() != 65534:
        sys.exit("Expected unprivileged package installer")
    install(TARGET, INBOX, "/usr/bin/uv", "/usr/bin/python3")
    if sys.argv[1]:
        overlay(TARGET, Path("/workspace"), sys.argv[1])
