"""Plan and fetch locked wheels without executing any project code on the host."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import hashlib
from http.client import HTTPException, HTTPSConnection
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import tomllib

from . import bootstrap, ui, vm, wire
from .project import SAFE_ENV

CACHE = Path.home() / ".cache/blastdoor/wheels"
PYPI = "https://files.pythonhosted.org"


@dataclass(frozen=True)
class Wheel:
    name: str
    url: str
    sha256: str
    size: int

    @property
    def label(self):
        name, version, *_ = self.name.split("-", 2)
        return f"{name.replace('_', '-')}=={version}"


def artifact(item):
    url = item["url"]
    digest = item["hash"]
    size = item["size"]
    if (not isinstance(url, str) or not url.startswith(PYPI)
            or not re.fullmatch(r"/packages/[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}/[a-zA-Z0-9._+-]+\.whl", url[len(PYPI):])
            or not isinstance(digest, str) or not re.fullmatch("sha256:[a-f0-9]{64}", digest)
            or type(size) is not int or not 0 < size <= wire.WHEEL_LIMIT):
        raise ValueError("Invalid wheel URL, SHA-256 or size")
    name = url.rsplit("/", 1)[1]
    if not wire.valid_wheel(name):
        raise ValueError("Invalid wheel filename")
    return Wheel(name, url, digest[7:], size)


def download(host, path, limit):
    conn = HTTPSConnection(host, timeout=20)
    try:
        conn.request("GET", path, headers={"User-Agent": "blastdoor-wheel-cache"})
        response = conn.getresponse()
        if response.status != 200:
            raise ConnectionError(f"{host} returned HTTP {response.status} for {path.rsplit('/', 1)[-1]}")
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Download exceeds size limit")
        return data
    except (HTTPException, OSError) as exc:
        raise ConnectionError(f"Could not fetch {path} from {host} on the host: {exc}") from exc
    finally:
        conn.close()


def save(path, data):
    with tempfile.NamedTemporaryFile(dir=CACHE, delete=False) as tmp:
        tmp.write(data)
    os.replace(tmp.name, path)


def native_files(name, version):
    # The project's own wheel is absent from uv.lock. Cache the exact release's
    # PyPI metadata and verify its wheel digest on every use.
    path = CACHE / f"{name}-{version}.json"
    if not path.is_file():
        ui.stage("Fetching", f"release metadata for {name}=={version}")
    try:
        raw = path.read_bytes() if path.is_file() else download(
            "pypi.org", f"/pypi/{name}/{version}/json", 2 << 20)
        files = [{"url": f["url"], "hash": "sha256:" + f["digests"]["sha256"], "size": f["size"]}
                 for f in json.loads(raw)["urls"] if f["packagetype"] == "bdist_wheel" and not f["yanked"]]
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise RuntimeError(f"Failed to read native wheel metadata for {name}=={version}: {exc}") from exc
    if not files:
        raise ValueError(f"No published wheels for {name}=={version}")
    if not path.exists():
        save(path, raw)
    return files


def native_pin(snapshot, lock, requirements):
    """An exact pin for the editable project requests its native extension."""
    projects = {p["name"] for p in tomllib.loads(lock)["package"] if p["source"] == {"editable": "."}}
    pin = None
    for spec in requirements:
        name, _, version = spec.partition("==")
        name = re.sub(r"[-_.]+", "-", name.lower())
        if name not in projects:
            continue
        module = name.replace("-", "_")
        if pin or not version or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", module):
            raise ValueError("Use one exact module==VERSION pin for the native project")
        # A tag may omit a zero patch level, e.g. v1.2.dev3 for 1.2.0.dev3.
        tags = ["v" + version]
        short = re.sub(r"^(\d+\.\d+)\.0(?=\.dev)", r"\1", version)
        if short != version:
            tags.append("v" + short)
        available = snapshot.git("tag", "--list", *tags).decode().splitlines()
        tag = next((t for t in tags if t in available), None)
        if not tag:
            raise ValueError(f"Missing local Git tag for {module}=={version}")
        pin = f"{module}=={version} {tag}"
    return pin


def plan(snapshot, steps, fetch=False):
    bootstrap.validate(False, steps)
    ops = dict(steps)
    if "uv" not in ops:
        return "", []
    if fetch:
        CACHE.mkdir(parents=True, mode=0o700, exist_ok=True)
    entry = next((e for e in snapshot.entries if e.path == "uv.lock"), None)
    if not entry or entry.size > 4 << 20:
        raise ValueError("Offline uv installation requires a tracked root uv.lock up to 4 MiB in scope")
    lock = snapshot.git("cat-file", "blob", entry.oid).decode()
    native = None
    module = ""
    pin = ops.get("native")
    if ops["uv"].startswith("pip install "):
        try:
            pin = native_pin(snapshot, lock, ops["uv"].split()[2:])
        except (KeyError, TypeError) as exc:
            raise ValueError("Invalid package in uv.lock") from exc
    if pin:
        spec, tag = pin.split()
        module, version = spec.split("==")
        # Compare committed Rust inputs, never invoke cargo or the project build backend.
        paths = ("--", "Cargo.lock", "Cargo.toml", "src", "crates")
        current = snapshot.git("ls-tree", "-r", snapshot.commit, *paths)
        if not current or current != snapshot.git("ls-tree", "-r", "refs/tags/" + tag, *paths):
            raise ValueError(f"Rust inputs differ from {tag}. Review the native wheel pin.")
        native = (module, version, tag, native_files(module, version) if fetch else None)
    request = json.dumps([lock, ops["uv"], native])
    result = subprocess.run(["/usr/bin/python3", "-I", vm.HOST / "select_wheels.py"],
                            cwd="/", env=SAFE_ENV, input=request, capture_output=True, text=True, timeout=20)
    if result.returncode:
        raise ValueError(result.stderr.strip()[-300:] or "Wheel selection failed. Check python3-packaging.")
    try:
        items = [artifact(item) for item in json.loads(result.stdout)]
    except (TypeError, KeyError) as exc:
        raise ValueError("Missing wheel metadata in lockfile") from exc
    if len(items) > wire.WHEEL_COUNT or sum(w.size for w in items) > wire.WHEEL_TOTAL:
        raise ValueError("Wheel set exceeds the guest package budget")
    return module, items


def checked(wheel, data):
    if len(data) != wheel.size or hashlib.sha256(data).hexdigest() != wheel.sha256:
        raise ValueError(f"Wheel verification failed for {wheel.name}")
    return data


def cache(wheel):
    path = CACHE / wheel.sha256
    if path.is_file():
        checked(wheel, path.read_bytes())
        return "Cached"
    data = download("files.pythonhosted.org", wheel.url[len(PYPI):], wheel.size)
    save(path, checked(wheel, data))
    return "Downloaded"


def prepare(snapshot, steps):
    start = time.monotonic()
    ui.stage("Resolving", "dependencies from uv.lock")
    module, items = plan(snapshot, steps, fetch=True)
    total = len(items)
    size = ui.size(sum(item.size for item in items))
    missing = [item for item in items if not (CACHE / item.sha256).is_file()]
    ui.stage("Checking", f"{total} wheel{'s' if total != 1 else ''} ({size})")
    if missing:
        names = missing[0].label if len(missing) == 1 else f"{len(missing)} wheels"
        ui.stage("Downloading", f"{names} ({ui.size(sum(item.size for item in missing))})")
    cached = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = {pool.submit(cache, item): item for item in items}
        for index, job in enumerate(as_completed(jobs), 1):
            item = jobs[job]
            action = job.result()
            cached += action == "Cached"
            ui.stage(action, f"{index:>{len(str(total))}}/{total}  {item.label} ({ui.size(item.size)})")
    ui.stage("Verified", f"{cached} cached, {total - cached} downloaded", start)
    return module, items


def negotiate(sock):
    sock.sendall(wire.WHEEL_MAGIC)
    tag, _ = wire.receive(sock, (b"D", b"E"))
    if tag != b"D":
        raise RuntimeError("Guest needs an update. Run blastdoor bootstrap in the root shell.")


def send(sock, module, items):
    tag, capability = wire.receive(sock, (b"D", b"E"))
    if tag != b"D":
        raise ConnectionError("Guest did not accept the snapshot")
    stream = capability == wire.WHEEL_PROGRESS
    total = len(items)
    packages = f"{total} package{'s' if total != 1 else ''}"
    ui.stage("Sending", f"{total} verified wheel{'s' if total != 1 else ''} to the guest")
    wire.send(sock, b"P" if stream else b"D", module.encode())
    sock.sendall(len(items).to_bytes(2, "big"))
    for item in items:
        data = checked(item, (CACHE / item.sha256).read_bytes())
        wire.send(sock, b"F", item.name.encode())
        sock.sendall(len(data).to_bytes(4, "big") + data)
        if wire.take(sock, 32).hex() != item.sha256:
            raise ConnectionError("Guest wheel digest mismatch")
    start = time.monotonic()
    ui.stage("Installing", f"{packages} with uv in the guest (offline)")
    previous = sock.gettimeout()
    try:
        # Progress is a bounded, ordered sequence of fixed codes. Never print
        # guest-controlled strings or restart the timeout on each update.
        phases = [(b"R", "Resolved", packages), (b"P", "Prepared", packages),
                  (b"I", "Finalizing", "read-only dependencies")] if stream else []
        while True:
            remaining = start + 65 - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Offline uv installation timed out")
            sock.settimeout(remaining)
            tag, data = wire.receive(sock, (b"D", b"E", b"P"))
            if tag == b"E":
                raise RuntimeError("Offline uv installation failed in the guest")
            if tag == b"D" and not data:
                break
            if tag != b"P" or not phases or data != phases[0][0]:
                raise ConnectionError("Invalid guest installation progress")
            _, verb, message = phases.pop(0)
            ui.stage(verb, message)
    finally:
        sock.settimeout(previous)
    ui.stage("Installed", f"{packages} (/opt/deps)", start)
