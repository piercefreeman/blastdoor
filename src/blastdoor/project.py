"""A deliberately small YAML profile and a bounded Git object reader."""
from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess

from . import bootstrap

MAX_BYTES = 64 << 20
MAX_FILES = 10000
# Both controllers pass seconds to signal.alarm(), which accepts a C int.
MAX_ALARM_MINUTES = (2**31 - 1) // 60
SAFE_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_ALLOW_PROTOCOL": "",
            "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}


@dataclass(frozen=True)
class Profile:
    name: str
    source: Path
    scope: str = "."
    runtime: str = "reader"
    model: str = "claude-mythos-5-2"
    minutes: int = 30
    max_requests: int = 20
    max_tokens: int = 4096
    bash: bool = False
    bootstrap: tuple[tuple[str, str], ...] = ()

    def fingerprint(self):
        data = json.dumps(asdict(self), default=str, sort_keys=True).encode()
        return hashlib.sha256(data).hexdigest()


def load(path):
    path = Path(path).resolve()
    with path.open("rb") as f:
        raw = f.read(8193)
    if len(raw) > 8192:
        raise ValueError("Profile exceeds 8 KiB")
    values = {}
    # Restricted YAML subset. Command text stays inert on the host.
    steps = []
    script = []
    in_bootstrap = False
    for num, line in enumerate(raw.decode().splitlines(), 1):
        if in_bootstrap == "script" and (not line.strip() or line.startswith(" ")):
            script.append(line)
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if in_bootstrap and line.startswith(" "):
            steps.append(bootstrap.parse_step(line, num))
            continue
        in_bootstrap = False
        header = re.fullmatch(r"bootstrap: *(?:([|]-?) *)?(?:#.*)?", line)
        if header:
            if "bootstrap" in values:
                raise ValueError("Duplicate bootstrap")
            values["bootstrap"] = steps
            in_bootstrap = "script" if header[1] else "list"
            continue
        match = re.fullmatch(r'([a-z_]+): +([a-zA-Z0-9./~_][a-zA-Z0-9./~_+-]*)(?: +#.*)? *', line)
        if not match:
            raise ValueError(f"Line {num}: expected key: value (plain scalars only)")
        key, val = match.groups()
        if key == "bootstrap" or key not in Profile.__dataclass_fields__ or key in values:
            raise ValueError(f"Unknown or duplicate key: {key}")
        values[key] = val
    if not {"name", "source"} <= values.keys():
        raise ValueError("name and source are required")
    if not re.fullmatch("[a-z][a-z0-9_-]{0,39}", values["name"]):
        raise ValueError("Use a short lowercase name")
    if not re.fullmatch(r"claude-[a-z0-9.-]{1,80}", values.get("model", "claude-mythos-5-2")):
        raise ValueError("Use a Claude API model ID")
    if values.get("runtime", "reader") not in ("reader", "claude-code"):
        raise ValueError("runtime must be reader or claude-code")
    if {"bash", "bootstrap"} & values.keys() and values.get("runtime") != "claude-code":
        raise ValueError("bash and bootstrap require runtime: claude-code")
    if "bootstrap" in values:
        if script:
            steps = bootstrap.parse_script(script)
        if not steps:
            raise ValueError("bootstrap needs at least one step")
        values["bootstrap"] = tuple(steps)
    if "bash" in values:
        if values["bash"] not in ("true", "false"):
            raise ValueError("Use bash: true or bash: false")
        values["bash"] = values["bash"] == "true"
    bootstrap.validate(values.get("bash", False), steps)
    if values.get("runtime") == "claude-code" and {"max_requests", "max_tokens"} & values.keys():
        raise ValueError("Claude Code controls its own usage. Remove max_requests and max_tokens.")
    for key, minimum, maximum in (("minutes", 1, MAX_ALARM_MINUTES), ("max_requests", 1, 100), ("max_tokens", 256, 16384)):
        if key in values:
            if not values[key].isdigit() or not minimum <= int(values[key]) <= maximum:
                raise ValueError(f"{key} must be {minimum} to {maximum}")
            values[key] = int(values[key])
    scope = values.get("scope", ".")
    if scope != "." and any(p in ("", ".", "..") for p in scope.split("/")):
        raise ValueError("scope must be a relative Git path or .")
    values["source"] = (path.parent / Path(values["source"]).expanduser()).resolve(strict=True)
    return Profile(**values)


@dataclass(frozen=True)
class Entry:
    path: str
    oid: str
    size: int
    executable: bool = False


def excluded(name):
    sensitive = {".claude", ".credentials.json", ".claude.json", ".mcp.json", ".ssh", ".aws", ".gnupg", ".git", ".netrc", ".npmrc", ".pypirc",
                 ".kube", ".docker", "credentials", "credentials.json", "secrets.yml",
                 "id_rsa", "id_ed25519", ".env", ".envrc"}
    return any(part in sensitive or part.startswith(".env.") or
               part.endswith((".pem", ".key", ".p12", ".pfx", ".kdbx", ".jks"))
               for part in name.lower().split("/"))


class Snapshot:
    def __init__(self, profile):
        self.root = profile.source
        if not (self.root / ".git").exists():
            raise ValueError("source must be a Git checkout root")
        self.commit = self.git("rev-parse", "--verify", "HEAD^{commit}").decode().strip()
        self.entries = []
        self.skipped = []
        self.total = 0
        for row in self.git("ls-tree", "-rzl", self.commit).split(b"\0"):
            if not row:
                continue
            meta, raw = row.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            name = raw.decode()
            if profile.scope != "." and name != profile.scope and not name.startswith(profile.scope + "/"):
                continue
            if (not name.isprintable() or len(raw) > 1024 or
                    any(p in ("", ".", "..") for p in name.split("/"))):
                raise ValueError("Unsafe Git path")
            if kind != b"blob" or mode not in (b"100644", b"100755") or excluded(name):
                self.skipped.append(name)
                continue
            self.total += int(size)
            if self.total > MAX_BYTES or len(self.entries) >= MAX_FILES:
                raise ValueError("Narrow scope to at most 64 MiB and 10,000 files")
            self.entries.append(Entry(name, oid.decode(), int(size), mode == b"100755"))
        if not self.entries:
            raise ValueError("No eligible tracked files in scope")

    def git(self, *args):
        return subprocess.check_output(["git", "--no-replace-objects", "-c", "core.fsmonitor=false",
                                        "-C", self.root, *args], env=SAFE_ENV, stdin=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, timeout=30)

    def blobs(self):
        # Only local object IDs, no checkout, git filters, worktree paths or hooks.
        proc = subprocess.Popen(["git", "--no-replace-objects", "-C", self.root, "cat-file", "--batch"],
                                env=SAFE_ENV, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL)
        try:
            for item in self.entries:
                proc.stdin.write(item.oid.encode() + b"\n")
                proc.stdin.flush()
                if proc.stdout.readline(160) != f"{item.oid} blob {item.size}\n".encode():
                    raise ValueError("Snapshot changed or local Git blob unavailable")
                data = proc.stdout.read(item.size)
                if len(data) != item.size or proc.stdout.read(1) != b"\n":
                    raise ValueError("Truncated Git object")
                yield data
        finally:
            proc.stdin.close()
            proc.stdout.close()
            proc.kill()
            proc.wait()

    def describe(self):
        return f"{self.commit[:12]}  ({len(self.entries):,} files, {self.total:,} bytes, {len(self.skipped)} excluded)"
