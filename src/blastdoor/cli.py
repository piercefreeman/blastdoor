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

from . import image, installer, native, sessions, ui, vm, wheels
from .chat import Chat
from .project import Snapshot, load
from .ui import display


def parser():
    p = ui.Parser(prog="blastdoor", usage="%(prog)s [OPTIONS] COMMAND ...",
                  description="Run Claude in a diskless Firecracker microVM.")
    cmds = p.add_subparsers(prog=p.prog, dest="action", required=True, title="Commands", metavar="COMMAND")
    cmds.add_parser("ls", help="list background sessions")
    attach = cmds.add_parser("attach", help="open a running terminal (Ctrl+B then d to detach)")
    attach.add_argument("session", nargs="?", help="session ID (profile name)")
    attach.add_argument("--bash", action="store_true", help="open a separate Bash shell in the same guest")
    attach.add_argument("--no-mouse", action="store_true", help=argparse.SUPPRESS)  # Legacy, now the default.
    for action, help_text in (("diff", "preview text changes in the running guest"),
                              ("export", "write a Git patch to stdout")):
        command = cmds.add_parser(action, help=help_text)
        command.add_argument("session", nargs="?", help="session ID (profile name)")
    bootstrap = cmds.add_parser("bootstrap", help="install the current local guest and host service")
    bootstrap.add_argument("--reader", action="store_true", help="install the reader (default Claude Code)")
    bootstrap.add_argument("--slot", type=int, default=1, help="host service number, 1 to 99 (default 1)")
    mode = bootstrap.add_mutually_exclusive_group()
    mode.add_argument("--sudo", action="store_true", help="install using an existing sudo authorization")
    mode.add_argument("--check", action="store_true", help="build the kit without installing anything")
    mode.add_argument("--emit", action="store_true", help=argparse.SUPPRESS)
    setup = cmds.add_parser("setup", help="build trusted host inputs without any project files")
    setup.add_argument("--claude", action="store_true", help="build a separate Claude Code admin kit")
    setup.add_argument("--install", action="store_true", help="install one service and start/stop policy via sudo")
    setup.add_argument("--out", type=Path, help="new output directory for the kit")
    for action, desc in (("plan", "inspect the snapshot without KVM or API calls"),
                         ("run", "launch in the background and print the attach command"),
                         ("test", "boot and read the snapshot back without API calls")):
        command = cmds.add_parser(action, help=desc)
        command.add_argument("profile", type=Path, help="path to a YAML profile")
        if action == "run":
            command.add_argument("-f", "--foreground", action="store_true", help="run in this terminal without tmux")
            command.add_argument("--local", action="store_true", help="VM file browser, no API calls")
        if action == "test":
            command.add_argument("--slot", type=int, default=1, help="service number to test (default 1)")
        if action == "plan":
            command.add_argument("--files", action="store_true", help="list eligible files")
    status = cmds.add_parser("status", help="show guest and chat counters")
    status.add_argument("--watch", action="store_true", help="refresh every two seconds")
    stop = cmds.add_parser("stop", help="stop the dedicated VM")
    for command in (status, stop):
        command.add_argument("session", nargs="?", help="session ID (profile name)")
        command.add_argument("--claude", action="store_true", help="select the Claude Code service")
    doctor = cmds.add_parser("doctor", help="check local prerequisites")
    doctor.add_argument("--claude", action="store_true", help="check the native Claude service")
    for command in (setup, status, stop, doctor):
        command.add_argument("--slot", type=int, help="host service number, 1 to 99 (default 1)")
    return p


def report(message, state):
    with tempfile.NamedTemporaryFile("w", dir=state.parent, delete=False) as tmp:
        tmp.write(message)
    os.replace(tmp.name, state)


def interrupt(*_):
    raise KeyboardInterrupt


def expired(*_):
    raise RuntimeError("Session deadline reached")


def doctor(service):
    checks = [
        ("KVM visible to host", Path("/dev/kvm").is_char_device()),
        ("Private runtime directory", vm.RUNTIME.is_dir()),
        ("Cgroup v2", Path("/sys/fs/cgroup/cgroup.controllers").is_file()),
        ("Pinned kernel", vm.KERNEL.is_file() and vm.digest(vm.KERNEL.read_bytes()) == vm.PIN),
        ("Firecracker and jailer", all(os.access("/usr/local/bin/" + n, os.X_OK) for n in ("firecracker", "jailer"))),
        ("tmux for background sessions", os.access(sessions.TMUX, os.X_OK)),
        ("System CA roots", Path("/etc/ssl/certs/ca-certificates.crt").is_file()),
        (f"Installed {service.unit}", (vm.SYSTEM / service.unit).is_file()),
    ]
    for title, check in checks:
        label, tone = ("ok", "success") if check else ("missing", "error")
        print(ui.paint(f"{label:<7}", tone), title, sep="  ")
    missing = sum(not result for _, result in checks)
    if missing:
        print(ui.paint(f"{missing} of {len(checks)} checks failed", "warning"))
    else:
        ui.done("Passed", f"all {len(checks)} checks")
    return int(bool(missing))


def setup(args, service):
    if args.claude and args.install:
        raise ValueError("Use blastdoor bootstrap to install the Claude Code service")
    out = args.out or ("claude-kit" if args.claude else "host-kit") + service.suffix
    start = time.monotonic()
    ui.progress("Building", service.unit)
    if args.claude:
        digest = image.prepare(out, service.number)
    elif args.install and not args.out:
        with tempfile.TemporaryDirectory() as work:
            digest = vm.prepare(Path(work) / "kit", True, service.number)
    else:
        digest = vm.prepare(out, args.install, service.number)
    ui.done("Installed" if args.install else "Prepared", service.unit, start)
    if args.out or not args.install:
        ui.field("Kit", display(str(Path(out).resolve())))
    ui.note(f"SHA256  {digest}")
    ui.note("No project or login data included.")


def plan(profile, files):
    snapshot = Snapshot(profile)
    print(ui.paint(profile.name, "bold"), ui.paint(f" {profile.runtime}  {profile.minutes} min", "dim"))
    ui.field("Snapshot", snapshot.describe())
    ui.field("Scope", f"{profile.scope}  (Git HEAD)")
    ui.field("Sandbox", "No guest NIC or drives")
    ui.field("Model", profile.model)
    if profile.runtime == "claude-code":
        ui.field("Access", "Ephemeral Claude login, API and OAuth relay")
        ui.field("Tools", "Read, Glob, Grep" + (", Bash (manual mode)" if profile.bash else ""))
        if profile.bash:
            ui.field("Work", "/work (disposable copy), /workspace (read-only original)")
        if "uv" in dict(profile.bootstrap):
            module, locked = wheels.plan(snapshot, profile.bootstrap)
            size = ui.size(sum(w.size for w in locked))
            ui.field("Packages", f"{len(locked)} locked wheels ({size})"
                     + (f" and the {module} native extension" if module else ""))
        for i, (op, value) in enumerate(profile.bootstrap, 1):
            description = "Bash script" if op in ("run", "script") else f"{op} {value}"
            ui.field("Bootstrap" if i == 1 else "", f"{i}. {description}")
    else:
        ui.field("Limits", f"{profile.max_requests} attempts, {profile.max_tokens:,} output tokens per response")
    for name in snapshot.skipped:
        ui.field("Excluded", name)
    if files:
        for i, item in enumerate(snapshot.entries, 1):
            print(ui.paint(f"{i:5}", "dim"), item.path)


def run(args, key):
    if args.action == "bootstrap":
        return installer.run(args)
    if args.action == "ls":
        sessions.listing()
        return 0
    if args.action == "attach":
        if args.bash:
            return sessions.access(args.session, "bash")
        return sessions.attach(args.session)
    if args.action in ("diff", "export"):
        return sessions.access(args.session, args.action)
    if args.action in ("status", "stop", "doctor", "setup"):
        service = vm.Service("claude-code" if args.claude else "reader",
                             1 if args.slot is None else args.slot)
    if args.action == "doctor":
        return doctor(service)
    if args.action == "setup":
        setup(args, service)
        return 0
    if args.action in ("status", "stop"):
        if args.session and (args.claude or args.slot is not None):
            raise ValueError("Specify either a session ID or service flags")
        session = sessions.resolve(args.session) if args.session else None
        if session:
            service = session.service
        if args.action == "stop":
            sessions.stop(service, session)
            ui.done("Stopped", session.name if session else service.unit)
            return 0
        while True:
            info = vm.status(service.unit)
            if session and not sessions.still_running(session):
                print(ui.paint(session.name, "bold"), "ended.")
                return 0
            active = info.get("ActiveState", "unavailable")
            tone = {"active": "success", "failed": "error"}.get(active, "dim")
            print(ui.paint(service.unit, "bold"), ui.paint(active, tone), flush=True)
            ui.note(display(vm.summary(info)))
            if active == "active":
                try:
                    ui.note(display(service.state.read_text()[:512]))
                except FileNotFoundError:
                    pass
            if not args.watch:
                return 0
            time.sleep(2)
    profile = load(args.profile)
    if args.action == "plan":
        plan(profile, args.files)
        return 0
    if not Path("/dev/kvm").is_char_device():
        raise RuntimeError("KVM is hidden here. Run from your regular host terminal.")
    local = args.action == "run" and args.local
    if profile.runtime == "claude-code" and local:
        raise ValueError("Use a reader profile for --local. Native Claude Code needs connectivity.")
    if args.action == "run" and not args.foreground:
        sessions.launch(profile, args.profile, local, key)
        return 0
    if args.action == "test":
        return execute(profile, True, local, key, number=args.slot)
    return execute(profile, False, local, key)


def execute(profile, testing, local, key, ready=lambda: None, *, number=1):
    service = vm.Service(profile.runtime, number)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, interrupt)
    signal.signal(signal.SIGALRM, expired)
    snapshot = Snapshot(profile)
    print(ui.paint(profile.name, "bold"), ui.paint(snapshot.describe(), "dim"), flush=True)

    def update(message):
        report(message, service.state)

    if profile.runtime == "claude-code":
        native.run(profile, snapshot, testing, update, ready, unit=service.unit)
        return 0
    if not testing and not local:
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise RuntimeError("Interactive API chat requires a terminal")
        print(ui.paint("API charges apply.", "warning"), "Only messages and attached text go to Anthropic.")
        if key:
            validate_key(key)
    else:
        key = None
    ui.progress("Starting", service.unit)
    with vm.session(snapshot, service.unit) as reader:
        signal.alarm(profile.minutes * 60)
        try:
            if testing:
                for i in range(len(reader.entries)):
                    reader.read(i)
                ui.done("Verified", f"{len(reader.entries):,} files in the guest")
                ui.note("No API requests.")
            else:
                ready()
                if not local and not key:
                    key = getpass.getpass("Anthropic API key (hidden, this session only): ")
                    validate_key(key)
                Chat(profile, reader, key).loop(update)
        finally:
            signal.alarm(0)
    return 0


def validate_key(key):
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise ValueError("Expected an Anthropic API key")


def main():
    args = parser().parse_args()
    if os.geteuid() == 0:
        ui.error("Use the regular login for this CLI. For host updates run /usr/local/sbin/blastdoor bootstrap.")
        return 1
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    key = os.environ.pop("ANTHROPIC_API_KEY", None)
    try:
        return run(args, key)
    except KeyboardInterrupt:
        print("\n" + ui.paint("Interrupted.", "dim", sys.stderr), file=sys.stderr)
        return 130
    except subprocess.CalledProcessError as e:
        ui.error(f"{display(Path(e.cmd[0]).name)} failed ({e.returncode}). Check the host service and permissions.")
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
        ui.error(display(str(e)))
    return 1
