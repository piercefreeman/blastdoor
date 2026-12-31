"""Detached controllers. Each installed system unit gets a private tmux server."""
from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import pwd
import re
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import time

from . import changes, native, ui, vm, wire
from .project import SAFE_ENV

CONFIG = Path(__file__).with_name("session.conf")
FULLSCREEN = CONFIG.with_name("fullscreen.conf")
TMUX = "/usr/bin/tmux"


@dataclass(frozen=True)
class Session:
    service: vm.Service
    name: str
    created: int
    attached: bool

    def row(self):
        seconds = max(0, int(time.time()) - self.created)
        age = f"{seconds // 60}m{seconds % 60:02}s"
        return (self.name, self.service.runtime, "attached" if self.attached else "detached", age,
                f"blastdoor attach {self.name}")


def runtime():
    path = vm.RUNTIME
    st = path.lstat()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise PermissionError("Expected a private login runtime directory")
    return path


def socket_path(service):
    return runtime() / f"blastdoor-{service.slot}.tmux"


def environment():
    # Don't persist the caller's environment or credentials in the tmux server.
    term = os.environ.get("TERM", "xterm-256color")
    # SSH forwards TERM, but the server may lack Ghostty's terminfo entry.
    if term == "xterm-ghostty":
        term = "xterm-256color"
    env = {**SAFE_ENV, "HOME": pwd.getpwuid(os.getuid()).pw_dir, "LC_ALL": "C.UTF-8",
           "SHELL": "/bin/sh", "TERM": term}
    if "NO_COLOR" in os.environ or env["TERM"] == "dumb":
        env["NO_COLOR"] = "1"
    return env


def tmux(service, *args, start=False):
    if not os.access(TMUX, os.X_OK):
        raise RuntimeError("Install tmux for background sessions or use run --foreground")
    flags = ["-f", str(CONFIG)] if start else ["-N"]
    return [TMUX, "-u", "-S", str(socket_path(service)), *flags, *args]


def lookup(service):
    path = socket_path(service)
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
        raise PermissionError("Unexpected Blastdoor socket")
    fmt = "#{session_name} #{session_created} #{session_attached}"
    result = subprocess.run(tmux(service, "list-sessions", "-F", fmt), env=environment(),
                            capture_output=True, text=True, timeout=5)
    if result.returncode:
        if "no server running" in result.stderr or not path.exists() or "Connection refused" in result.stderr:
            return None
        raise RuntimeError(f"Cannot query the {service.slot} terminal")
    match = re.fullmatch(r"([a-z][a-z0-9_-]{0,39}) (\d+) (\d+)", result.stdout.strip())
    if not match:
        raise RuntimeError(f"Unexpected {service.slot} terminal metadata")
    name, created, clients = match.groups()
    return Session(service, name, int(created), int(clients) > 0)


def current():
    return [s for service in vm.services() if (s := lookup(service)) is not None]


def listing():
    rows = [s.row() for s in current()]
    if not rows:
        print("No background sessions.")
        ui.command("blastdoor run PROFILE.yml")
        return
    rows.insert(0, ("ID", "RUNTIME", "STATE", "AGE", "ATTACH"))
    widths = [max(map(len, column)) for column in zip(*rows)]
    narrow = sys.stdout.isatty() and sum(widths) + 8 > shutil.get_terminal_size().columns
    for i, row in enumerate(rows):
        # Pad the raw cells before adding ANSI sequences.
        cells = [value.ljust(width) for value, width in zip(row[:-1], widths)]
        if not i:
            header = cells if narrow else [*cells, row[-1]]
            print(ui.paint("  ".join(header).rstrip(), "dim"))
            continue
        cells[0] = ui.paint(cells[0], "bold")
        if row[2] == "attached":
            cells[2] = ui.paint(cells[2], "success")
        cells[3] = ui.paint(cells[3].rstrip() if narrow else cells[3], "dim")
        print("  ".join(cells) + ("\n  " if narrow else "  ") + ui.paint(row[-1], "command"))


def resolve(target):
    sessions = current()
    if target:
        matches = [s for s in sessions if s.name == target]
        # Older clients printed these shortcuts. An exact profile name wins.
        if not matches and target in ("reader", "claude"):
            runtime_name = "claude-code" if target == "claude" else "reader"
            matches = [s for s in sessions if s.service.runtime == runtime_name]
        sessions = matches
    if not sessions:
        raise RuntimeError("No matching background session. See blastdoor ls")
    if len(sessions) != 1:
        raise RuntimeError("Multiple sessions match. Specify a unique session ID. See blastdoor ls")
    return sessions[0]


def access(target, action):
    session = resolve(target)
    meta = changes.metadata(session)
    shell = action == "bash"
    if shell and not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise RuntimeError("Bash requires an interactive terminal")
    with vm.connect(session.service.unit, wire.ACCESS_PORT, wire.ACCESS) as sock:
        if (wire.receive(sock, (b"H",))[1].hex() != meta["token"] or not still_running(session)):
            raise RuntimeError("Session changed. Check blastdoor ls")
        if shell:
            ui.note("Guest Bash in /work. Exit or press Ctrl-] to close just this shell.")
            wire.send(sock, b"S")
            size = native.dimensions()
            wire.send(sock, b"W", size)
            native.terminal(sock, size)
        else:
            wire.send(sock, b"D")
            patch = changes.receive(sock, meta)
            changes.show(patch, action == "export")
    return 0


def _legacy_guest(session):
    # Older controllers did not track alternate-screen state. A running
    # 0.10.1 Rex session can also predate the guest upgrade.
    try:
        status = session.service.state.read_text()
    except FileNotFoundError:
        return False
    if not status.startswith(f"{session.name} | Claude Code | "):
        return False
    if status.endswith(" | legacy guest"):
        return True
    rex = os.environ.get("TERM_PROGRAM") == "rex" or os.environ.get("TERM") == "xterm-rex"
    return rex and status.endswith(" min") and not changes.manifest(session.service.unit).exists()


def _restore_history(session, env, *, no_mouse=False):
    # Load the terminal overrides before tmux opens the attaching client's tty.
    # Include row zero then discard it. tmux clamps negative row numbers to
    # zero when history is empty, and will paint the visible pane itself.
    pane = f"={session.name}:"
    options = []
    if session.service.runtime == "claude-code" and not no_mouse:
        # One private server per VM. Load the additional bindings only when
        # the guest owns scrollback, before the new client opens its tty.
        condition = "1" if _legacy_guest(session) else "#{||:#{alternate_on},#{mouse_any_flag}}"
        options = ["if-shell", "-F", "-t", pane, condition, f"source-file '{FULLSCREEN}'", ";"]
    cmd = tmux(session.service, "source-file", str(CONFIG), ";", *options,
               "capture-pane", "-p", "-S", "-1000", "-E", "0", "-t", pane)
    result = subprocess.run(cmd, env=env, capture_output=True, timeout=5)
    if result.returncode:
        raise RuntimeError("Could not prepare the terminal. Check blastdoor ls")
    history, _, _ = result.stdout.removesuffix(b"\n").rpartition(b"\n")
    if history:
        print(ui.display(history.decode("utf-8", "replace")))
    # tmux clears the visible rows on entry. Push the replay into the local
    # terminal's scrollback first, including the last line of detached output.
    print("\n" * (shutil.get_terminal_size().lines - 1), end="", flush=True)


def attach(target, *, no_mouse=False):
    session = resolve(target)
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise RuntimeError("Attaching requires an interactive terminal")
    env = environment()
    ui.note("Ctrl+B then d detaches.")
    _restore_history(session, env, no_mouse=no_mouse)
    # Direct exec gives tmux control of the terminal, including resize and signals.
    os.execve(TMUX, tmux(session.service, "attach-session", "-E", "-t", "=" + session.name), env)


class Busy(RuntimeError):
    pass


@contextmanager
def transition(slot):
    # Serialize starts and stops before the worker acquires its lifetime VM lock.
    with (runtime() / f"blastdoor-{slot}.transition").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy(f"{slot} is already starting or stopping") from None
        yield


def still_running(expected):
    session = lookup(expected.service)
    return session is not None and (session.name, session.created) == (expected.name, expected.created)


def stop(service, expected=None):
    with transition(service.slot):
        # The selected controller could have exited and its service been reused.
        if expected and not still_running(expected):
            raise RuntimeError("Session changed. Check blastdoor ls before stopping it")
        vm.system("stop", unit=service.unit)
        # A controller may still be waiting for an API key or network response.
        session = lookup(service) if os.access(TMUX, os.X_OK) else None
        if session:
            result = subprocess.run(tmux(service, "kill-session", "-t", "=" + session.name),
                                    env=environment(), capture_output=True, timeout=5)
            if result.returncode and lookup(service):
                raise RuntimeError("VM stopped but its terminal is still active")


def launch(profile, path, local, key):
    start = time.monotonic()
    # Serialize attempts with the same ID, including across different runtimes.
    with transition("name-" + profile.name):
        if any(s.name == profile.name for s in current()):
            raise RuntimeError(f"Already running. Use blastdoor attach {profile.name}")
        available = sorted((s for s in vm.services() if s.runtime == profile.runtime), key=lambda s: s.number)
        for service in available:
            try:
                with transition(service.slot):
                    if lookup(service):
                        continue
                    # A foreground controller has no tmux socket.
                    info = vm.status(service.unit)
                    if info.get("LoadState") != "loaded" or info.get("ActiveState") not in ("inactive", "failed"):
                        continue
                    _start(service, profile, path, local, key)
                    break
            except Busy:
                continue
        else:
            used = {s.number for s in available if (vm.SYSTEM / s.unit).is_file()}
            number = next((n for n in range(1, 100) if n not in used), None)
            flag = " --claude" if profile.runtime == "claude-code" else ""
            hint = ""
            if number:
                hint = f" Build another kit with 'blastdoor setup{flag} --slot {number}', then install it as root."
            raise RuntimeError(f"No free {profile.runtime} service. See blastdoor ls.{hint}")
    detail = ui.paint(f"({profile.runtime}, {profile.minutes} min)", "dim")
    ui.done("Started", f"{profile.name} {detail}", start)
    ui.command(f"blastdoor attach {profile.name}")


def _wait_for_start(work, service, progress, deadline):
    result = work / "result"
    pending = b""
    next_check = 0
    while True:
        # The worker closes the progress writer before publishing its result.
        # Always drain once after seeing that result, including on failure.
        finished = result.exists()
        while True:
            try:
                chunk = os.read(progress, 8192)
            except BlockingIOError:
                break
            if not chunk:
                break
            *lines, pending = (pending + chunk).split(b"\n")
            if len(pending) > 1024:
                raise ValueError("Invalid startup event")
            for line in lines:
                verb, message, start = json.loads(line)
                if not (isinstance(verb, str) and verb.isalpha() and isinstance(message, str)
                        and message.isprintable() and (start is None or type(start) is float)):
                    raise ValueError("Invalid startup event")
                ui.stage(verb, message, start)
        if finished:
            message = result.read_text()
            if message != "ready":
                raise RuntimeError(message)
            return
        now = time.monotonic()
        if now >= deadline:
            raise RuntimeError("Startup timed out. Check blastdoor ls and blastdoor status")
        if now >= next_check:
            if not lookup(service) and not result.exists():
                raise RuntimeError("Background controller exited during startup. Try run --foreground")
            next_check = now + .2
        select.select([progress], [], [], .1)


def _start(service, profile, path, local, key):
    # A one-shot FIFO avoids putting the API key in argv, tmux environment,
    # pane history or any persistent file. The worker revalidates the profile.
    request = json.dumps([str(path.resolve()), profile.fingerprint(),
                          local, key if service.runtime == "reader" and not local else None, service.number]).encode()
    with tempfile.TemporaryDirectory(prefix="blastdoor-", dir=runtime()) as tmp:
        work = Path(tmp)
        fifo = work / "input"
        os.mkfifo(fifo, 0o600)
        os.mkfifo(work / "progress", 0o600)
        fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        try:
            if len(request) > os.fpathconf(fd, "PC_PIPE_BUF"):
                raise ValueError("Launch parameters exceed the private pipe limit")
            os.write(fd, request)
            size = shutil.get_terminal_size((110, 32))
            cmd = tmux(service, "new-session", "-d", "-s", profile.name, "-c", "/",
                       "-x", str(size.columns), "-y", str(size.lines),
                       sys.executable, "-I", "-m", "blastdoor.worker", str(work), start=True)
            ui.progress("Starting", profile.name)
            progress = os.open(work / "progress", os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                subprocess.run(cmd, env=environment(), check=True, timeout=10)
                deadline = time.monotonic() + (300 if "uv" in dict(profile.bootstrap) else 90)
                _wait_for_start(work, service, progress, deadline)
            finally:
                os.close(progress)
        finally:
            os.close(fd)
