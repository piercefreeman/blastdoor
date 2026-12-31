import argparse
import getpass
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
import tempfile
import time

from . import vm, image, native
from .chat import Chat, display
from .project import Snapshot, load

RUNTIME = vm.RUNTIME
STATE = RUNTIME / "blastdoor.status"


def parser():
    p = argparse.ArgumentParser(prog="blastdoor", description="Diskless Firecracker sessions for Claude")
    cmds = p.add_subparsers(dest="action", required=True)
    setup = cmds.add_parser("setup", help="build trusted host inputs without any project files")
    setup.add_argument("--claude", action="store_true", help="build a separate Claude Code admin kit")
    setup.add_argument("--install", action="store_true", help="install one service and start/stop policy via sudo")
    setup.add_argument("--out", type=Path, help="new output directory (default host-kit for build only)")
    for action, desc in (("plan", "inspect the snapshot without KVM or API calls"),
                         ("run", "start the VM, open chat, then stop the VM"),
                         ("test", "boot and read the snapshot back without API calls")):
        command = cmds.add_parser(action, help=desc)
        command.add_argument("profile", type=Path)
        if action == "run":
            command.add_argument("--local", action="store_true", help="VM file browser, no API calls")
        if action == "plan":
            command.add_argument("--files", action="store_true", help="list eligible files")
    status = cmds.add_parser("status", help="show guest and chat counters")
    status.add_argument("--watch", action="store_true")
    stop = cmds.add_parser("stop", help="stop the dedicated VM")
    for command in (status, stop):
        command.add_argument("--claude", action="store_true", help="select the Claude Code service")
    doctor = cmds.add_parser("doctor", help="check local prerequisites")
    doctor.add_argument("--claude", action="store_true", help="check the native Claude service")
    return p


def report(message, state=STATE):
    with tempfile.NamedTemporaryFile("w", dir=RUNTIME, delete=False) as tmp:
        tmp.write(message)
    os.replace(tmp.name, state)


def interrupt(*_):
    raise KeyboardInterrupt


def expired(*_):
    raise RuntimeError("Session deadline reached")


def doctor(claude=False):
    unit = image.SERVICE if claude else vm.UNIT
    ok = True
    for title, check in [
        ("KVM visible to host", Path("/dev/kvm").is_char_device()),
        ("Private runtime directory", RUNTIME.is_dir()),
        ("Cgroup v2", Path("/sys/fs/cgroup/cgroup.controllers").is_file()),
        ("Pinned kernel", vm.KERNEL.is_file() and vm.digest(vm.KERNEL.read_bytes()) == vm.PIN),
        ("Firecracker and jailer", all(os.access("/usr/local/bin/" + n, os.X_OK) for n in ("firecracker", "jailer"))),
        ("System CA roots", Path("/etc/ssl/certs/ca-certificates.crt").is_file()),
        ("Installed service", (Path("/etc/systemd/system") / unit).is_file()),
    ]:
        print(f"{'ok' if check else 'missing':>7}  {title}")
        ok &= check
    return 0 if ok else 1


def run(args, key):
    if args.action == "doctor":
        return doctor(args.claude)
    claude_state = RUNTIME / "blastdoor-claude.status"
    if args.action == "setup":
        if args.claude:
            if args.install:
                raise ValueError("Use setup --claude and stage the separate kit as an administrator")
            image.prepare(args.out or "claude-kit")
            return 0
        if args.install and not args.out:
            with tempfile.TemporaryDirectory() as work:
                vm.prepare(Path(work) / "kit", True)
        else:
            vm.prepare(args.out or "host-kit", args.install)
        return 0
    if args.action == "status":
        while True:
            info = vm.status(image.SERVICE if args.claude else vm.UNIT)
            state = claude_state if args.claude else STATE
            print(vm.summary(info), flush=True)
            if info.get("ActiveState") == "active" and state.is_file():
                print(display(state.read_text()[:512]), flush=True)
            if not args.watch:
                return 0
            time.sleep(2)
    if args.action == "stop":
        vm.system("stop", unit=image.SERVICE if args.claude else vm.UNIT)
        return 0
    profile = load(args.profile)
    snapshot = Snapshot(profile)
    print(f"{profile.name} | {snapshot.describe()}")
    if args.action == "plan":
        print(f"Git HEAD | scope {profile.scope} | no guest NIC or drives | {profile.minutes} min")
        if profile.runtime == "claude-code":
            print(f"{profile.model} | official Claude Code | ephemeral Claude login | API and OAuth relay")
        else:
            print(f"{profile.model} | {profile.max_requests} attempts | {profile.max_tokens} output tokens per response")
        for name in snapshot.skipped:
            print("Excluded", name)
        if args.files:
            for i, item in enumerate(snapshot.entries, 1):
                print(i, item.path)
        return 0
    if not Path("/dev/kvm").is_char_device():
        raise RuntimeError("KVM is hidden here. Run from your regular host terminal.")
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)
    signal.signal(signal.SIGALRM, expired)
    if profile.runtime == "claude-code":
        if args.action == "run" and args.local:
            raise ValueError("Use a reader profile for --local. Native Claude Code needs connectivity.")
        def update(message):
            report(message, claude_state)
        try:
            native.run(profile, snapshot, args.action == "test", update)
        finally:
            if claude_state.is_file() and not (Path("/run/blastdoor-claude/bridge/guest.sock").exists()):
                claude_state.unlink(missing_ok=True)
        return 0
    if args.action == "run" and not args.local:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise RuntimeError("Interactive API chat requires a terminal")
        print("Only your messages and explicitly attached text go to Anthropic. API charges apply.")
        if not key:
            key = getpass.getpass("Anthropic API key (hidden, this session only): ")
        if not key or not key.isascii() or not key.isprintable() or " " in key:
            raise ValueError("Expected an Anthropic API key")
    else:
        key = None
    print("Starting jailed session…", flush=True)
    with vm.session(snapshot) as reader:
        signal.alarm(profile.minutes * 60)
        try:
            if args.action == "test":
                for i in range(len(reader.entries)):
                    reader.read(i)
                print("Guest round trip verified for every selected file. No API requests.")
            else:
                Chat(profile, reader, key).loop(report)
        finally:
            signal.alarm(0)
            STATE.unlink(missing_ok=True)
    return 0


def main():
    args = parser().parse_args()
    if os.geteuid() == 0:
        print("Run blastdoor as your normal user. Only setup --install invokes sudo.", file=sys.stderr)
        return 1
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    key = os.environ.pop("ANTHROPIC_API_KEY", None)
    try:
        return run(args, key)
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except subprocess.CalledProcessError as e:
        print(f"blastdoor: {Path(e.cmd[0]).name} failed ({e.returncode}). Check the host service and permissions.", file=sys.stderr)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
        print("blastdoor:", display(str(e)), file=sys.stderr)
    return 1
