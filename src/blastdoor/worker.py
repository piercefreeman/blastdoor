"""Private tmux entry point. Report startup events separately from the terminal."""
import json
import os
from pathlib import Path
import resource
import subprocess
import sys

from . import cli, sessions, ui
from .project import load


def main():
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    work = Path(sys.argv[1])
    if (work.parent != sessions.runtime() or not work.name.startswith("blastdoor-")
            or work.is_symlink() or work.stat().st_uid != os.getuid()):
        raise RuntimeError("Invalid session directory")
    started = False

    def forward(event):
        # A single bounded write per event, with no terminal or guest output.
        data = json.dumps(event).encode() + b"\n"
        if len(data) > 1024:
            raise ValueError("Startup event too large")
        os.write(progress, data)

    def notify(message="ready"):
        nonlocal started, token
        if token is not None:
            ui.startup_sink.reset(token)
            token = None
            os.close(progress)
        temp = work / "pending"
        temp.write_text(message)
        temp.replace(work / "result")
        started = True

    token = None
    try:
        fd = os.open(work / "input", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            path, expected, local, key, number = json.loads(os.read(fd, os.fpathconf(fd, "PC_PIPE_BUF")))
        finally:
            os.close(fd)
        profile = load(path)
        if expected != profile.fingerprint():
            raise RuntimeError("Profile changed during startup")
        progress = os.open(work / "progress", os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        os.set_blocking(progress, True)
        token = ui.startup_sink.set(forward)
        cli.execute(profile, False, local, key, notify, number=number)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        message = ui.display(str(exc))
        if not started:
            notify(message or "Unable to start the session")
        else:
            ui.error(message)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
