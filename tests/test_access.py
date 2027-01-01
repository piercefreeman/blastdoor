import contextlib
import hashlib
import io
import os
from pathlib import Path
import pty
import shutil
import select
import struct
import subprocess
import sys
import tempfile
import termios
import unittest
from unittest.mock import patch

from blastdoor import changes, cli, native, sessions, vm, wire
from blastdoor.host import guest_access as guest
from blastdoor.project import Profile


class Channel:
    """In-memory pipe pair for testing the framing without a VM or Unix sockets."""
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    def recv(self, size):
        if not select.select([self.reader], [], [], 3)[0]:
            raise TimeoutError("No response")
        return os.read(self.reader, size)

    def sendall(self, data):
        while data:
            data = data[os.write(self.writer, data):]

    def close(self):
        if self.reader is not None:
            os.close(self.reader)
            os.close(self.writer)
            self.reader = self.writer = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class AccessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(vm, "RUNTIME", self.root))
        self.session = sessions.Session(vm.CLAUDE, "sample", 20, False)
        self.base = self.root / "workspace"
        self.work = self.root / "work"
        self.work.mkdir()
        (self.base / "src").mkdir(parents=True)
        (self.base / "src/a.py").write_text("before\n")
        (self.base / "src/old").write_text("bye\n")
        (self.base / "src/empty").touch()
        self.originals = {str(p.relative_to(self.base)): (hashlib.sha256(p.read_bytes()).hexdigest(), False)
                          for p in self.base.rglob("*") if p.is_file()}
        self.meta = dict(originals=self.originals, scope="src", skipped=["src/excluded"])
        shutil.copytree(self.base, self.work, dirs_exist_ok=True)

    def channel(self):
        r1, w1 = os.pipe()
        r2, w2 = os.pipe()
        a, b = Channel(r1, w2), Channel(r2, w1)
        for s in (a, b):
            self.addCleanup(s.close)
        return a, b

    def export(self):
        host, client = self.channel()
        guest.send_changes(client, "", self.base, self.work)
        return changes.receive(host, self.meta)

    def test_patch_round_trip_with_git(self):
        self.assertEqual(self.export(), b"")
        (self.work / "src/a.py").write_text("after\n")
        (self.work / "src/new file").write_text("new text without a newline")
        (self.work / "src/empty-new").touch()
        (self.work / "src/old").unlink()
        (self.work / "src/empty").unlink()
        patch_bytes = self.export()
        self.assertIn(b"-before\n+after\n", patch_bytes)
        self.assertEqual((self.base / "src/a.py").read_text(), "before\n")
        repo = self.root / "repo"
        shutil.copytree(self.base, repo)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        for opts in (["--check"], []):
            subprocess.run(["git", "apply", *opts, "-"], input=patch_bytes, cwd=repo, check=True)
        for path in (self.work / "src").iterdir():
            self.assertEqual((repo / "src" / path.name).read_bytes(), path.read_bytes())
        for deleted in ("old", "empty"):
            self.assertFalse((repo / "src" / deleted).exists())

    def test_reject_unsafe_changes_on_host(self):
        for path in ("../outside", "/etc/passwd", "src/../bad", "src/.Git/config",
                     "src/.env.local", "src/a.key", "src/../original", "src/bad\nname", "src/./a",
                     "src/.claude/config", "src/excluded", "src/excluded/link", "elsewhere", "src/a.py"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                changes.validate(path, b"A", self.meta)
        for old, new in ((b"wrong base", b"attack"), (b"before\n", b"\x00"), (b"before\n", b"\x1b]52;hidden\x07")):
            host, client = self.channel()
            wire.send(client, b"M", b"src/a.py")
            for data in (old, new):
                client.sendall(struct.pack("!I", len(data)) + data)
            wire.send(client, b"X")
            with self.assertRaises(ValueError):
                changes.receive(host, self.meta)
        host, client = self.channel()
        wire.send(client, b"A", b"src/new")
        client.sendall(struct.pack("!I", wire.MAX_EDIT + 1))
        with self.assertRaisesRegex(ValueError, "limit"):
            changes.receive(host, self.meta)

    def test_reject_links_and_special_files(self):
        entry = self.work / "src/new"
        for fn in (lambda: entry.symlink_to(self.root), lambda: entry.symlink_to(self.base / "src/a.py"),
                   lambda: os.link(self.base / "src/a.py", entry), lambda: os.mkfifo(entry)):
            fn()
            with self.assertRaises((OSError, ValueError)):
                self.export()
            entry.unlink()

    def test_native_link_keeps_imports_pointing_to_work(self):
        library = self.root / "deps/src/src.abi3.so"
        library.parent.mkdir(parents=True)
        library.touch()
        work = self.root / "fresh"
        work.mkdir()
        env = {"PYTHONPATH": "/opt/deps"}
        with patch("os.chdir") as cd, patch("os.statvfs") as fs:
            fs.return_value.f_flag = os.ST_NOEXEC
            link = guest.prepare(env, "src", self.base, work, self.root / "deps")
        cd.assert_called_once_with(work)
        self.assertEqual((work / link).resolve(), library)
        self.assertEqual(env["PYTHONPATH"], f"{work}:/opt/deps")
        self.assertTrue(os.access(work / "src/a.py", os.W_OK))
        (work / link).unlink()
        (work / link).symlink_to("/opt/deps/" + link)
        self.assertEqual(list(guest.changes(self.base, work, link)), [])

    def test_bound_session_and_cleanup(self):
        profile = Profile("sample", self.root, runtime="claude-code", bash=True)
        snapshot = type("Snapshot", (), {"commit": "123", "skipped": []})
        host, client = self.channel()
        wire.send(client, b"A")
        with changes.enable(host, profile, snapshot, vm.CLAUDE.unit, self.originals, True):
            _, token = wire.receive(client, (b"A",))
            self.assertEqual(changes.metadata(self.session)["token"], token.hex())
            self.assertEqual(changes.manifest(vm.CLAUDE.unit).stat().st_mode & 0o777, 0o600)
            for real in (True, False):
                local, peer = self.channel()
                wire.send(peer, b"H", token if real else b"different")
                with patch.object(sessions, "resolve", return_value=self.session), \
                        patch.object(sessions, "still_running", return_value=True), \
                        patch.object(vm, "connect", return_value=local) as connect, \
                        patch.object(native, "dimensions", return_value=b"size"), \
                        patch.object(native, "terminal") as terminal, patch("os.execve") as execute, \
                        patch("sys.stdin.isatty", return_value=True), patch("sys.stdout.isatty", return_value=True):
                    args = cli.parser().parse_args(["attach", "sample", "--bash"])
                    if real:
                        self.assertEqual(cli.run(args, None), 0)
                        connect.assert_called_once_with(vm.CLAUDE.unit, wire.ACCESS_PORT, wire.ACCESS)
                        self.assertEqual(wire.receive(peer, (b"S",)), (b"S", b""))
                        self.assertEqual(wire.receive(peer, (b"W",)), (b"W", b"size"))
                        terminal.assert_called_once_with(local, b"size")
                    else:
                        with self.assertRaisesRegex(RuntimeError, "Session changed"):
                            cli.run(args, None)
                        terminal.assert_not_called()
                    execute.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "bash: true"):
            changes.metadata(self.session)
        with self.assertRaisesRegex(ValueError, "Claude Code"):
            changes.metadata(sessions.Session(vm.READER, "sample", 20, False))

    def test_export_stdout_is_only_the_patch(self):
        (self.work / "src/a.py").write_text("after\n")
        expected = self.export()
        for action in ("export", "diff"):
            local, peer = self.channel()
            token = b"t" * 16
            wire.send(peer, b"H", token)
            guest.send_changes(peer, "", self.base, self.work)
            buf = io.BytesIO()
            with patch.object(sessions, "resolve", return_value=self.session), \
                    patch.object(sessions, "still_running", return_value=True), \
                    patch.object(vm, "connect", return_value=local), \
                    patch.object(changes, "metadata", return_value=self.meta | {"token": token.hex()}), \
                    contextlib.redirect_stdout(io.TextIOWrapper(buf)) as out:
                self.assertEqual(cli.run(cli.parser().parse_args([action, "sample"]), None), 0)
                out.flush()
                self.assertEqual(buf.getvalue(), expected)
            self.assertEqual(wire.receive(peer, (b"D",)), (b"D", b""))

    def test_real_shell_pty_and_resize(self):
        local, remote = self.channel()
        # Exercise the exact guest PTY loop in a separate process with no host login.
        script = """import os
from blastdoor.host.guest_access import serve
class Pipe:
    def settimeout(self, _): pass
    def fileno(self): return 0
    def sendall(self, data): os.write(1, data)
    def recv(self, size): return os.read(0, size)
serve(Pipe(), b'token', '')
"""
        child = subprocess.Popen([sys.executable, "-I", "-c", script],
                                 stdin=remote.reader, stdout=remote.writer, cwd=self.work,
                                 env={"PATH": "/usr/bin:/bin", "HOME": str(self.root), "TERM": "xterm-256color"})
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        remote.close()
        self.assertEqual(wire.receive(local, (b"H",))[1], b"token")
        wire.send(local, b"S")
        wire.send(local, b"W", struct.pack("!HH", 24, 80))
        output = b""
        while b"guest " not in output:
            output += wire.receive(local, (b"O",))[1]
        wire.send(local, b"I", b"printf 'would run' > unwanted")
        while b"unwanted" not in output:
            output += wire.receive(local, (b"O",))[1]
        wire.send(local, b"I", b"\x03")
        prompt = b""
        while b"guest " not in prompt:
            prompt += wire.receive(local, (b"O",))[1]
        wire.send(local, b"W", struct.pack("!HH", 35, 101))
        wire.send(local, b"I", b"stty size; printf 'shell edit' > src/a.py; exit\n")
        while True:
            tag, chunk = wire.receive(local, (b"O", b"X"))
            if tag == b"X":
                break
            output += chunk
        self.assertEqual(child.wait(timeout=3), 0)
        self.assertFalse((self.work / "unwanted").exists())
        self.assertIn(b"35 101", output)
        self.assertIn(b"+shell edit", self.export())

    def test_native_terminal_paste_and_selection(self):
        local, remote = self.channel()
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        termios.tcsetwinsize(slave, (30, 90))
        original = termios.tcgetattr(slave)
        script = """import os, sys
from blastdoor import native
reader, writer = map(int, sys.argv[1:])
class Pipe:
    def fileno(self): return reader
    def sendall(self, data): os.write(writer, data)
    def recv(self, size): return os.read(reader, size)
native.terminal(Pipe(), native.dimensions(), 'test')
"""
        child = subprocess.Popen([sys.executable, "-I", "-c", script, str(remote.reader), str(remote.writer)],
                                 stdin=slave, stdout=slave, pass_fds=(remote.reader, remote.writer),
                                 env=sessions.environment())
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        remote.close()
        wire.send(local, b"O", b"\x1b[?100")
        wire.send(local, b"O", b"2h\x1b]52;c;test\x07\x1b[?2004hready")
        output = b""
        while b"ready" not in output:
            self.assertTrue(select.select([master], [], [], 3)[0])
            output += os.read(master, 4096)
        self.assertEqual(output, b"\x1b[?2004hready")
        paste = "\x1b[200~café\nsecond line\x1b[201~".encode()
        for sent in (paste, b"\x03"):
            os.write(master, sent)
            received = b""
            while len(received) < len(sent):
                received += wire.receive(local, (b"I",))[1]
            self.assertEqual(received, sent)
        wire.send(local, b"X", b"\0")
        self.assertEqual(child.wait(timeout=3), 0)
        self.assertEqual(termios.tcgetattr(slave), original)
        self.assertIn(b"\x1b[?2004l", os.read(master, 4096))

    def test_clipboard_shortcuts(self):
        config = sessions.CONFIG.read_text()
        self.assertIn("set-clipboard external", config)
        self.assertIn("set-option -g mouse off", config)
        self.assertIn("set-window-option -g alternate-screen on", config)
        self.assertIn("smcup@:rmcup@:kmous@:E3@:indn@", config)
        self.assertNotIn("MouseDrag", config)
        self.assertNotIn("WheelUp", config)
        self.assertIn("Enter send-keys -X copy-selection-and-cancel", config)
        self.assertEqual(native.Screen().render(b"safe\x1b]52;c;payload\x07"), "safe")
        with patch.object(sessions, "attach") as attach:
            cli.run(cli.parser().parse_args(["attach", "sample"]), None)
            cli.run(cli.parser().parse_args(["attach", "--no-mouse", "sample"]), None)
        self.assertEqual(attach.call_count, 2)
        self.assertFalse(attach.call_args_list[0].kwargs["no_mouse"])
        self.assertTrue(attach.call_args_list[1].kwargs["no_mouse"])
        legacy = sessions.FULLSCREEN.read_text()
        self.assertIn("set-option -g mouse on", legacy)
        self.assertIn("MouseDragEnd1Pane send-keys -X copy-selection-and-cancel", legacy)
        for direction, code in (("Up", 64), ("Down", 65)):
            line, = (line for line in legacy.splitlines() if line.startswith(f"bind-key -n Wheel{direction}Pane"))
            self.assertEqual(line, f"bind-key -n Wheel{direction}Pane send-keys Escape '[<{code};1;1M'")
        self.assertNotIn("-N 3", legacy)
        self.assertNotIn("send-keys Page", legacy)
        self.assertNotIn("set-clipboard", legacy)
