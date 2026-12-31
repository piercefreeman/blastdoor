import contextlib
from dataclasses import replace
import io
import os
from pathlib import Path
import pty
import select
import stat
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from unittest.mock import patch

from blastdoor import cli, image, sessions, vm
from blastdoor.project import load


class Sessions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(vm, "RUNTIME", self.root))
        self.enterContext(patch.object(vm, "SYSTEM", self.root))
        self.status = self.enterContext(patch.object(vm, "status", return_value={
            "LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead"
        }))
        for base in (vm.READER, vm.CLAUDE):
            (self.root / base.unit).touch()
        self.path = self.root / "a profile; with spaces.yml"
        self.path.write_text("name: test\nsource: .\n")
        self.reader = sessions.Session(vm.READER, "test", int(time.time()), False)
        self.native = sessions.Session(vm.CLAUDE, "example", int(time.time()), True)

    def test_defaults_and_foreground(self):
        args = cli.parser().parse_args
        with patch.object(Path, "is_char_device", return_value=True), patch.object(
            sessions, "launch"
        ) as launch, patch.object(cli, "execute") as execute:
            cli.run(args(["run", str(self.path), "--local"]), None)
            launch.assert_called_once_with(load(self.path), self.path, True, None)
            execute.assert_not_called()
            cli.run(args(["run", str(self.path), "--foreground"]), "dummy")
            execute.assert_called_once_with(load(self.path), False, False, "dummy")
            cli.run(args(["test", str(self.path)]), None)
            execute.assert_called_with(load(self.path), True, False, None, number=1)
            launch.assert_called_once()

    def test_resolution_and_listing(self):
        self.assertEqual(sessions.current(), [])
        with self.assertRaisesRegex(RuntimeError, "No matching"):
            sessions.resolve(None)
        with patch.object(sessions, "current", return_value=[self.reader]):
            self.assertEqual(sessions.resolve(None), self.reader)
            self.assertEqual(sessions.resolve("test"), self.reader)
        with patch.object(sessions, "current", return_value=[self.reader, self.native]):
            with self.assertRaisesRegex(RuntimeError, "Multiple sessions"):
                sessions.resolve(None)
            self.assertEqual(sessions.resolve("example"), self.native)
            self.assertEqual(sessions.resolve("claude"), self.native)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                cli.run(cli.parser().parse_args(["ls"]), None)
            for item in ("ID", "RUNTIME", "reader", "claude-code", "attached", "detached",
                         "blastdoor attach test", "blastdoor attach example"):
                self.assertIn(item, output.getvalue())

    def test_exact_name_beats_legacy_shortcut(self):
        reader = replace(self.reader, name="claude")
        with patch.object(sessions, "current", return_value=[reader, self.native]):
            self.assertEqual(sessions.resolve("claude"), reader)
        with patch.object(sessions, "current", return_value=[self.reader, replace(self.native, name="test")]):
            with self.assertRaisesRegex(RuntimeError, "Multiple sessions"):
                sessions.resolve("test")

    def test_two_claude_sessions(self):
        second = vm.Service("claude-code", 2)
        (self.root / second.unit).touch()
        self.path.write_text("name: another\nsource: .\nruntime: claude-code\n")
        running = {vm.CLAUDE: self.native}
        profile = load(self.path)
        with patch.object(sessions, "lookup", side_effect=running.get), patch.object(
            sessions, "_start"
        ) as start, contextlib.redirect_stdout(io.StringIO()) as output:
            sessions.launch(profile, self.path, False, None)
            start.assert_called_once_with(second, profile, self.path, False, None)
            self.assertIn("Started another (claude-code,", output.getvalue())
            self.assertIn("blastdoor attach another", output.getvalue())
            running[second] = replace(self.native, service=second, name="another")
            self.assertEqual(sessions.resolve("another").service, second)
            with self.assertRaisesRegex(RuntimeError, "Multiple sessions"):
                sessions.resolve("claude")
            with self.assertRaisesRegex(RuntimeError, "Already running"):
                sessions.launch(profile, self.path, False, None)
            with self.assertRaisesRegex(RuntimeError, "setup --claude --slot 3"):
                sessions.launch(replace(profile, name="third"), self.path, False, None)
            self.status.return_value = {"LoadState": "loaded", "ActiveState": "active", "SubState": "running"}
            vm.CLAUDE.state.write_text("first guest")
            second.state.write_text("second guest")
            cli.run(cli.parser().parse_args(["status", "another"]), None)
            self.status.assert_called_with("blastdoor-claude-2.service")
            self.assertIn("second guest", output.getvalue())
            self.assertNotIn("first guest", output.getvalue())
            with patch.object(vm, "system", side_effect=lambda *a, **kw: running.pop(second)) as system:
                cli.run(cli.parser().parse_args(["stop", "another"]), None)
                system.assert_called_once_with("stop", unit="blastdoor-claude-2.service")
            self.assertEqual(sessions.resolve(None), self.native)

    def test_reused_service(self):
        replacement = replace(self.native, name="replacement")
        with patch.object(sessions, "current", return_value=[self.native]), patch.object(
            sessions, "lookup", return_value=replacement
        ), patch.object(vm, "system") as system, contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaisesRegex(RuntimeError, "Session changed"):
                cli.run(cli.parser().parse_args(["stop", "example"]), None)
            system.assert_not_called()
            cli.run(cli.parser().parse_args(["status", "example", "--watch"]), None)
            self.assertIn("example ended", output.getvalue())

    def test_slot_validation_and_discovery(self):
        second = vm.Service("claude-code", 2)
        for name in ("blastdoor-claude-1.service", "blastdoor-claude-02.service",
                     "blastdoor-100.service", "blastdoor-x.service", second.unit):
            (self.root / name).touch()
        (self.root / "blastdoor-3.service").symlink_to(second.unit)
        self.assertEqual(list(vm.services()), [vm.READER, vm.CLAUDE, second])
        for invalid in ("1", False, 0, 100, -1):
            with self.assertRaises(ValueError):
                vm.Service("reader", invalid)
        with self.assertRaises(ValueError):
            vm.Service("../../other")
        for action in ("status", "stop"):
            with self.assertRaisesRegex(ValueError, "either"):
                cli.run(cli.parser().parse_args([action, "test", "--slot", "2"]), None)
        with patch.object(image, "prepare") as prepare:
            cli.run(cli.parser().parse_args(["setup", "--claude", "--slot", "2"]), None)
            prepare.assert_called_once_with("claude-kit-2", 2)

    def test_foreground_and_starting_services_are_skipped(self):
        (self.root / "blastdoor-2.service").touch()
        with patch.object(sessions, "_start") as start, contextlib.redirect_stdout(io.StringIO()):
            with sessions.transition("reader"):
                sessions.launch(load(self.path), self.path, True, None)
            self.assertEqual(start.call_args.args[0], vm.Service("reader", 2))
            self.status.side_effect = [{"LoadState": "loaded", "ActiveState": "active"},
                                       {"LoadState": "loaded", "ActiveState": "inactive"}]
            sessions.launch(load(self.path), self.path, True, None)
            self.assertEqual(start.call_args.args[0], vm.Service("reader", 2))

    def test_kit_has_separate_vmm_and_policy(self):
        for runtime in ("claude-code", "reader"):
            service = vm.Service(runtime, 2)
            out = self.root / runtime
            out.mkdir()
            for name in ("config.json", "initramfs.cpio.gz"):
                (out / name).write_bytes(b"test")
            with contextlib.redirect_stdout(io.StringIO()):
                files, checks = vm.finish_kit(out, service)
            self.assertEqual(checks.encode(), subprocess.check_output(["sha256sum", *files], cwd=out))
            unit = (out / service.unit).read_text()
            script = (out / "install.sh").read_text()
            base = service.unit.removesuffix(".service")
            self.assertIn(f"--id {base} ", unit)
            self.assertIn(f"RuntimeDirectory={base}\n", unit)
            self.assertIn(f"WorkingDirectory=/var/lib/{base}\n", unit)
            self.assertIn("MemoryMax=5G" if runtime == "claude-code" else "MemoryMax=768M", unit)
            self.assertIn("PrivateNetwork=yes", unit)
            self.assertIn(f"account=fc-{base}\n", script)
            self.assertIn(f'action.lookup("unit") == "{service.unit}"', script)
            subprocess.run(["bash", "-n", "install.sh"], cwd=out, check=True)

    def test_tmux_metadata_and_stale_socket(self):
        metadata = os.stat_result((stat.S_IFSOCK | 0o600, 0, 0, 1, os.getuid(), 0, 0, 0, 0, 0))
        with patch.object(sessions, "runtime", return_value=self.root), patch.object(
            Path, "lstat", return_value=metadata
        ), patch("os.access", return_value=True), patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "example 1234 1\n", "")
            self.assertEqual(sessions.lookup(vm.CLAUDE), sessions.Session(vm.CLAUDE, "example", 1234, True))
            run.return_value = subprocess.CompletedProcess([], 1, "", "no server running on socket")
            self.assertIsNone(sessions.lookup(vm.CLAUDE))

    def test_startup_failure_propagates(self):
        def failed(cmd, **kwargs):
            (Path(cmd[-1]) / "result").write_text("guest handshake failed")

        with patch("subprocess.run", side_effect=failed), patch("os.access", return_value=True), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaisesRegex(RuntimeError, "guest handshake failed"):
                sessions.launch(load(self.path), self.path, True, None)
        self.assertNotIn("blastdoor attach", output.getvalue())
        self.assertFalse(list(self.root.glob("blastdoor-*/input")))

    def test_attach_and_stop_select_runtime(self):
        with patch.object(sessions, "current", return_value=[self.native]), patch.object(
            sys.stdin, "isatty", return_value=True
        ), patch.object(sys.stdout, "isatty", return_value=True), patch.object(
            os, "execve"
        ) as execute, patch.object(vm, "system") as system, patch.dict(os.environ, TERM="xterm-ghostty"), \
                patch.object(sessions, "_restore_history") as restore:
            sessions.attach(None)
            _, argv, env = execute.call_args.args
            self.assertIn(str(sessions.socket_path(vm.CLAUDE)), argv)
            self.assertEqual(argv[-4:], ["attach-session", "-E", "-t", "=example"])
            restore.assert_called_once_with(self.native, env, no_mouse=False)
            self.assertEqual(env["TERM"], "xterm-256color")
            self.assertNotIn("ANTHROPIC_API_KEY", env)
            with patch.object(sessions, "lookup", side_effect=[self.native, None]):
                cli.run(cli.parser().parse_args(["stop", "example"]), None)
            system.assert_called_once_with("stop", unit=image.SERVICE)
            cli.run(cli.parser().parse_args(["stop"]), None)
            system.assert_called_with("stop", unit=vm.UNIT)

    def test_restore_scrollback_before_attach(self):
        self.enterContext(patch("shutil.get_terminal_size", return_value=os.terminal_size((80, 4))))
        self.enterContext(patch("os.access", return_value=True))
        for captured, expected in [
            (b"visible only\n", ""),
            (b"one\ntwo\nvisible\n", "one\ntwo\n"),
            (b"old\n\n", "old\n"),
            (b"\x1b[?1002htext\x1b]52;c;x\x07\nvisible\n", r"\u001b[?1002htext\u001b]52;c;x\u0007" + "\n"),
        ]:
            result = subprocess.CompletedProcess([], 0, captured, b"")
            with self.subTest(captured=captured), patch("subprocess.run", return_value=result) as run, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                sessions._restore_history(self.native, sessions.environment())
                cmd = run.call_args.args[0]
                self.assertIn(str(sessions.CONFIG), cmd)
                self.assertEqual(cmd[cmd.index("capture-pane"):], [
                    "capture-pane", "-p", "-S", "-1000", "-E", "0", "-t", "=example:",
                ])
                self.assertEqual(out.getvalue(), expected + "\n" * 3)

    def test_scrolling_for_running_rex_guest_and_fresh_sessions(self):
        self.enterContext(patch("os.access", return_value=True))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.dict(os.environ, TERM_PROGRAM="rex", TERM="xterm-256color"))
        run = self.enterContext(patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"", b"")))
        def condition(session, **kwargs):
            sessions._restore_history(session, sessions.environment(), **kwargs)
            cmd = run.call_args.args[0]
            if "if-shell" not in cmd:
                return None
            index = cmd.index("if-shell")
            self.assertEqual(cmd[index+1:index+4], ["-F", "-t", f"={session.name}:"])
            self.assertIn(str(sessions.FULLSCREEN), cmd[index+5])
            return cmd[index+4]

        auto = "#{||:#{alternate_on},#{mouse_any_flag}}"
        current = "example | Claude Code | claude-example | 600 min"
        self.assertEqual(condition(self.native), auto)
        vm.CLAUDE.state.write_text(current)
        self.assertEqual(condition(self.native), "1")
        self.assertIsNone(condition(self.native, no_mouse=True))
        self.assertIsNone(condition(self.reader))
        with patch.dict(os.environ, TERM_PROGRAM="ghostty"):
            self.assertEqual(condition(self.native), auto)
        sessions.changes.manifest(vm.CLAUDE.unit).touch()
        self.assertEqual(condition(self.native), auto)
        sessions.changes.manifest(vm.CLAUDE.unit).unlink()
        vm.CLAUDE.state.write_text(current + " | workspace guest")
        self.assertEqual(condition(self.native), auto)
        vm.CLAUDE.state.write_text(current + " | legacy guest")
        self.assertEqual(condition(self.native), "1")
        self.assertEqual(condition(replace(self.native, name="other")), auto)

    def test_conflicting_start(self):
        with patch.object(sessions, "lookup", return_value=replace(self.native, name="test")):
            with self.assertRaisesRegex(RuntimeError, "Already running"):
                sessions.launch(load(self.path), self.path, True, None)
        with sessions.transition("reader"), sessions.transition("claude"):
            with self.assertRaisesRegex(RuntimeError, "starting or stopping"):
                with sessions.transition("reader"):
                    self.fail("same slot acquired twice")

    def test_concurrent_vm_locks(self):
        with patch.object(vm, "status", return_value={"LoadState": "loaded", "ActiveState": "inactive"}), patch.object(
            vm, "system"
        ), vm.slot(vm.UNIT), vm.slot(image.SERVICE):
            with self.assertRaisesRegex(RuntimeError, "already running"):
                with vm.slot(image.SERVICE):
                    self.fail("service acquired twice")

    def test_unsafe_directory(self):
        self.root.chmod(0o755)
        with self.assertRaises(PermissionError):
            sessions.listing()

    def test_handoff_to_detached_pty(self):
        # Exercise the actual launcher, FIFO and worker with a stub terminal
        # multiplexer and a long-lived controller, without booting KVM.
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        process = None
        secret = "dummy-private-key"
        script = """
import os, sys, time
from pathlib import Path
from blastdoor import worker, vm, ui
vm.RUNTIME = Path(sys.argv[1]).parent
def execute(profile, testing, local, key, ready, *, number):
    assert number == 2
    assert os.isatty(0) and os.isatty(1)
    assert profile.name == "test" and not testing and not local
    assert key == "dummy-private-key"
    print("private-terminal-output", flush=True)
    ui.stage("Installing", "packages in the guest")
    # The launcher must flush the event before it gets a ready signal.
    deadline = time.monotonic() + 3
    while not (vm.RUNTIME / "seen").exists():
        if time.monotonic() > deadline:
            raise RuntimeError("Progress was not streamed during startup")
        time.sleep(.01)
    ui.stage("Installed", "guest packages", time.monotonic())
    ready()
    assert ui.startup_sink.get() is None
    print(input().upper(), flush=True)
worker.cli.execute = execute
raise SystemExit(worker.main())
"""
        def start(cmd, *, env, **kwargs):
            nonlocal process
            self.assertNotIn(secret, repr((cmd, env)))
            self.assertNotIn(str(self.path), repr((cmd, env)))
            self.assertEqual(cmd[-3:-1], ["-m", "blastdoor.worker"])
            process = subprocess.Popen([cmd[-5], "-I", "-c", script, cmd[-1]],
                                       env=env, stdin=slave, stdout=slave, stderr=slave,
                                       start_new_session=True)
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)

        second = vm.Service("reader", 2)
        (self.root / second.unit).touch()
        seen = self.root / "seen"

        class Output(io.StringIO):
            def flush(self):
                if "Installing packages in the guest" in self.getvalue():
                    seen.touch()
                super().flush()

        def lookup(service):
            if service == vm.READER:
                return replace(self.reader, name="occupied")
            if service == second and process and process.poll() is None:
                return replace(self.reader, service=second)
            return None

        with patch.dict(os.environ, ANTHROPIC_API_KEY=secret), patch.object(
            sessions, "lookup", side_effect=lookup
        ), patch("subprocess.run", side_effect=start), patch("os.access", return_value=True), contextlib.redirect_stdout(
            Output()
        ) as output:
            sessions.launch(load(self.path), self.path, False, secret)
        self.assertIn("blastdoor attach test", output.getvalue())
        self.assertLess(output.getvalue().index("Installed guest packages"), output.getvalue().index("Started test"))
        self.assertNotIn("private-terminal-output", output.getvalue())
        self.assertFalse(list(self.root.glob("blastdoor-*/progress")))
        self.assertNotIn(secret, output.getvalue())
        self.assertIsNone(process.poll())
        self.assertFalse(list(self.root.glob("blastdoor-*/input")))
        os.write(master, b"detached\n")
        self.assertEqual(process.wait(timeout=5), 0)
        self.assertIn(b"DETACHED", os.read(master, 4096))

    def start_tmux(self, service, app):
        if not os.access(sessions.TMUX, os.X_OK):
            self.skipTest("tmux not installed")
        cmd = sessions.tmux(service, "new-session", "-d", "-s", "test", "-x", "80", "-y", "24",
                            sys.executable, "-I", "-c", app, start=True)
        result = subprocess.run(cmd, env=sessions.environment(), capture_output=True, text=True, timeout=5)
        if result.returncode and "Operation not permitted" in result.stderr:
            self.skipTest("sandbox blocks tmux Unix sockets")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.addCleanup(subprocess.run, sessions.tmux(service, "kill-server"), capture_output=True)
        def tmux_output(*args):
            return subprocess.check_output(sessions.tmux(service, *args),
                                           env=sessions.environment(), text=True, timeout=5)
        self.assertEqual(tmux_output("show-options", "-gv", "mouse").strip(), "off")
        tmux_output("list-keys", "-T", "copy-mode", "PageDown")
        for _ in range(30):
            if "ready" in tmux_output("capture-pane", "-p"):
                break
            time.sleep(.05)
        self.assertEqual(sessions.resolve(None).name, "test")
        return tmux_output

    def attached_client(self, env):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        termios.tcsetwinsize(slave, (24, 80))
        script = ("from blastdoor import sessions, vm; from pathlib import Path; import sys; "
                  "vm.SYSTEM = vm.RUNTIME = Path(sys.argv[1]); sessions.attach('test')")
        proc = subprocess.Popen([sys.executable, "-I", "-c", script, str(self.root)],
                                stdin=slave, stdout=slave, stderr=slave, env=sessions.environment() | env)
        self.addCleanup(proc.wait)
        self.addCleanup(proc.kill)
        return proc, master

    def read_until(self, master, expected):
        data = b""
        deadline = time.monotonic() + 4
        while expected not in data and time.monotonic() < deadline and select.select([master], [], [], 3)[0]:
            data += os.read(master, 8192)
        self.assertIn(expected, data)
        return data

    def test_tmux_reattach_when_available(self):
        # Even a reader requesting mouse input must leave native selection alone.
        app = ("import os, tty; tty.setraw(0); "
               "os.write(1, b'old line\\r\\n' * 40 + b'\\x1b[?1002h\\x1b[?1006h\\x1b[?2004hready'); "
               "os.read(0, 1)")
        self.start_tmux(vm.READER, app)
        for _ in range(2):
            proc, master = self.attached_client({"TERM": "xterm-ghostty"})
            data = self.read_until(master, b"ready")
            self.assertIn(b"old line", data.split(b"\x1b[H")[0])
            self.assertIn(b"\x1b[?2004h", data)
            self.assertNotRegex(data, rb"\x1b\[\?(?:47|1047|1049|100[0236])h")
            self.assertTrue(sessions.resolve(None).attached)
            os.write(master, b"\x02d")
            self.assertEqual(proc.wait(timeout=4), 0)
            self.assertFalse(sessions.resolve(None).attached)

    def test_rex_wheel_events_when_available(self):
        # Begin like a 0.10.1 controller that dropped the alternate screen.
        # Then enter a tracked fullscreen pane and repeat the same gestures.
        vm.CLAUDE.state.write_text("test | Claude Code | claude-example | 600 min")
        app = r"""import os, tty
tty.setraw(0)
os.write(1, b'ready')
for index, expected in enumerate((b'\x1b[5~', b'\x1b[6~', b'\x1b[<64;1;1M', b'\x1b[<65;1;1M')):
    got = b''
    while len(got) < len(expected):
        got += os.read(0, len(expected)-len(got))
    assert got == expected, got
    os.write(1, b'\r\nwheel' + str(index).encode())
    if index == 1:
        os.write(1, b'\x1b[?1049hfullscreen')
os.read(0, 1)
"""
        tmux_output = self.start_tmux(vm.CLAUDE, app)
        proc, master = self.attached_client({"TERM_PROGRAM": "rex", "TERM": "xterm-256color"})
        self.read_until(master, b"ready")
        self.assertEqual(tmux_output("show-options", "-gv", "mouse").strip(), "on")
        for index, code in enumerate((64, 65, 64, 65)):
            os.write(master, f"\x1b[<{code};10;5M".encode())
            self.read_until(master, b"fullscreen" if index == 1 else f"wheel{index}".encode())
        os.write(master, b"\x02d")
        self.assertEqual(proc.wait(timeout=4), 0)
