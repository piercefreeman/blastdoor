"""Run with the host's isolated system Python and its packaging module."""
import json
import sys
import tomllib

from packaging.markers import Marker
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version


def select(lock, command, native):
    packages = {}
    for package in lock["package"]:
        name = package["name"]
        if name in packages:
            raise ValueError(f"Multiple versions of {name} in lockfile")
        packages[name] = package
    project = next((p for p in packages.values() if p["source"] == {"editable": "."}), None)
    if command.startswith("pip install "):
        pending = []
        for spec in command.split()[2:]:
            name, _, version = spec.partition("==")
            name = canonicalize_name(name)
            if name not in packages:
                raise ValueError(f"{name} is absent from uv.lock")
            package = packages[name]
            if package is project and native:
                pending.extend(package.get("dependencies", []))
                continue
            if version and Version(version) != Version(package["version"]):
                raise ValueError(f"Version of {name} differs from uv.lock")
            pending.append({"name": name})
    else:
        if not project:
            raise ValueError("Missing editable project in lockfile")
        dev = {d["name"]: d for d in project.get("dev-dependencies", {}).get("dev", [])}
        pending = list(project.get("dependencies", []))
        for name in command.split()[1:]:
            if name not in dev:
                raise ValueError(f"Not in the locked dev group: {name}")
            pending.append(dev[name])
    selected = {}
    seen = set()
    while pending:
        dep = pending.pop()
        if "marker" in dep and not Marker(dep["marker"]).evaluate():
            continue
        name = dep["name"]
        package = packages[name]
        if package["source"] != {"registry": "https://pypi.org/simple"}:
            raise ValueError(f"Only public PyPI wheels are supported for {name}")
        if name not in selected:
            selected[name] = (package["version"], package.get("wheels", []))
            pending.extend(package.get("dependencies", []))
        for extra in dep.get("extra", []):
            if (name, extra) not in seen:
                seen.add((name, extra))
                pending.extend(package["optional-dependencies"][extra])
    if native:
        name, version, tag, files = native
        if Version(tag[1:]) != Version(version):
            raise ValueError("Native wheel version differs from its Git tag")
        if not project or canonicalize_name(name) != project["name"] or name in selected:
            raise ValueError("Native wheel must match the locked project")
        if files is not None:
            selected[name] = (version, files)
    ranks = {tag: i for i, tag in enumerate(sys_tags())}
    result = []
    for name, (version, wheels) in sorted(selected.items()):
        matches = []
        for wheel in wheels:
            filename = wheel["url"].rsplit("/", 1)[-1]
            dist, release, _, tags = parse_wheel_filename(filename)
            if dist == canonicalize_name(name) and release == Version(version):
                rank = min((ranks[t] for t in tags if t in ranks), default=None)
                if rank is not None:
                    matches.append((rank, wheel))
        if not matches:
            raise ValueError(f"No compatible wheel for {name}=={version}")
        result.append(min(matches, key=lambda m: m[0])[1])
    return result


if __name__ == "__main__":
    try:
        if sys.version_info[:2] != (3, 14):
            raise ValueError("Wheel selection needs system Python 3.14")
        lock, command, native = json.load(sys.stdin)
        json.dump(select(tomllib.loads(lock), command, native), sys.stdout)
    except (KeyError, TypeError, ValueError) as exc:
        sys.exit(f"Cannot select locked wheels: {exc}")
