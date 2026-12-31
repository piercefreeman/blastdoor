import contextlib
from dataclasses import replace
import io
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from blastdoor import bootstrap, cli, image, native, vm, wire
from blastdoor.host import guest_check, native_guest as guest
from blastdoor.project import load


class Channel:
    def __init__(self, frames=()):
        self.output = bytearray()
        self.timeout = 15
        for tag, data in frames:
            wire.send(self, tag, data)
        self.input = io.BytesIO(self.output)
        self.output.clear()

    def sendall(self, buf):
        self.output.extend(buf)

    def recv(self, n):
        return self.input.read(n)

    def gettimeout(self):
        return self.timeout

    def settimeout(self, timeout):
        self.timeout = timeout

    def read_output(self):
        return Channel.from_bytes(self.output)

    @classmethod
    def from_bytes(cls, data):
        channel = cls()
        channel.input = io.BytesIO(data)
        return channel


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "profile.yml"
        self.header = "name: test\nsource: .\nruntime: claude-code\n"
        self.path.write_text(self.header + 'bash: true\nbootstrap:\n  - install: python3 curl jq\n'
                             '  - run: python -c "import ssl, urllib.request"\n')
        self.profile = load(self.path)

    def test_ordered_profile(self):
        self.assertTrue(self.profile.bash)
        self.assertEqual(self.profile.bootstrap, (
            ("install", "python3 curl jq"), ("run", 'python -c "import ssl, urllib.request"')))
        self.assertNotEqual(self.profile.fingerprint(), replace(self.profile, bootstrap=()).fingerprint())
        self.path.write_text(self.header + "bootstrap:\n  - run: 'echo a: b'\n")
        self.assertFalse(load(self.path).bash)
        self.assertEqual(load(self.path).bootstrap, (("run", "echo a: b"),))
        self.path.write_text(self.header)
        self.assertEqual(load(self.path).bootstrap, ())

    def test_bash_block_preserves_state_and_heredoc(self):
        self.path.write_text(self.header + """bootstrap: |  # one unprivileged shell
  message='a: b # c'
  mkdir job && cd job
  cat > result <<EOF
  # literal comment
    $message
  EOF
  printf '%s' "$message" | tr a-z A-Z >> result
bash: true
""")
        profile = load(self.path)
        self.assertTrue(profile.bash)
        self.assertEqual(len(profile.bootstrap), 1)
        op, script = profile.bootstrap[0]
        self.assertEqual(op, "script")
        self.assertFalse((self.root / "job").exists())
        self.assertEqual(bootstrap.decode(bootstrap.encode(True, profile.bootstrap))[1], [[op, script]])
        with patch.object(guest, "WORK", self.root):
            self.assertEqual(guest.run_step(script, {"PATH": "/usr/bin:/bin"}, 2), 0)
        self.assertEqual((self.root / "job/result").read_text(), "# literal comment\n  a: b # c\nA: B # C")

    def test_only_literal_leading_install_is_staged(self):
        self.path.write_text(self.header + "bootstrap: |-\n  # offline\n  uv pip install one==1.2 \\\n"
                             "      two-three\n  python -c 'import one'\n")
        steps = load(self.path).bootstrap
        self.assertEqual(steps, (("uv", "pip install one==1.2 two-three"),
                                 ("script", "python -c 'import one'\n")))
        for line in ("uv pip install $NAME", "uv pip install ./local.whl", "uv pip install one && echo two",
                     "uv pip install $(whoami)", "cat <<EOF\n  uv pip install one\n  EOF",
                     "if false; then\n    uv pip install one\n  fi"):
            with self.subTest(line=line):
                self.path.write_text(self.header + "bootstrap: |\n  " + line + "\n")
                self.assertEqual([op for op, _ in load(self.path).bootstrap], ["script"])

    def test_script_validation_and_plan(self):
        for text in ("", "  # empty", "    true\n  false", "  echo \x1b", "  echo \x00",
                     "  true\nbootstrap: |\n  true", "  echo " + "x" * 8192):
            with self.subTest(text=text[:32]), self.assertRaises(ValueError):
                self.path.write_text(self.header + "bootstrap: |\n" + text)
                load(self.path)
        self.path.write_text("name: test\nsource: .\nbootstrap: |\n  true\n")
        with self.assertRaisesRegex(ValueError, "claude-code"):
            load(self.path)
        self.path.write_text(self.header + f"bootstrap: |\n  touch {self.root}/must-never-exist\n")
        before = load(self.path).fingerprint()
        with patch.object(cli, "Snapshot") as snapshot, contextlib.redirect_stdout(io.StringIO()) as log:
            snapshot.return_value.skipped = []
            cli.run(cli.parser().parse_args(["plan", str(self.path)]), None)
        self.assertFalse((self.root / "must-never-exist").exists())
        self.assertNotIn("must-never-exist", log.getvalue())
        self.path.write_text(self.header + "bootstrap: |\n  true\n")
        self.assertNotEqual(before, load(self.path).fingerprint())

    def test_script_after_offline_wheels(self):
        steps = bootstrap.parse_script(["  uv pip install sample", "  uv --version", "  python -c 'import sample'"])
        payload = bootstrap.encode(False, steps)
        packages = self.root / "packages"
        packages.mkdir()
        for name in ("curl", "jq", "pip.whl"):
            (packages / name).touch()
        env = {"PATH": "/usr/bin:/bin"}
        with patch.object(guest, "PACKAGES", packages), patch.object(guest, "HOME", self.root), \
                patch("os.geteuid", return_value=65534), patch("os.getegid", return_value=65534), \
                patch.object(guest, "run_step", return_value=0) as run:
            self.assertIsNone(guest.configure(Channel(), payload, env))
            run.assert_not_called()
            env["PYTHONPATH"] = "/opt/deps"
            args = guest.configure(Channel(), payload, env)
        self.assertIn("Read,Glob,Grep", args)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], "uv --version\npython -c 'import sample'\n")
        self.assertIn("/opt/deps", env["PYTHONPATH"].split(":"))
        self.assertIn("pip.whl", env["PYTHONPATH"])
        self.assertEqual(env["PIP_NO_INDEX"], "1")
        self.assertIn(str(self.root / ".local/bin"), env["PATH"])

    def test_reject_malformed_or_reader_bootstrap(self):
        invalid = ["bash: yes", "bash: true\nbash: false", "bootstrap:", "bootstrap: ls",
                   "bootstrap:\n  - run: ls\nbootstrap:\n  - run: ls",
                   "bootstrap:\n  - run: |", "bootstrap:\n  - run: !!python",
                   "bootstrap:\n  - install: python3 nope", "bootstrap:\n  - host: ls",
                   "bootstrap:\n  - run: " + "a" * 1025, "bootstrap:\n" + "  - run: true\n" * 17]
        for value in invalid:
            with self.subTest(value=value[:60]), self.assertRaises(ValueError):
                self.path.write_text(self.header + value + "\n")
                load(self.path)
        for value in ("bash: true", "bootstrap:\n  - run: true"):
            self.path.write_text("name: test\nsource: .\n" + value + "\n")
            with self.assertRaisesRegex(ValueError, "claude-code"):
                load(self.path)
        for payload in (b'[1,[]]', b'[true,[["install","../file"]]]', b'[true,[["run",42]]]',
                        b'[false,[["host","anything"]]]', b'[false,{}]'):
            with self.assertRaises(ValueError):
                bootstrap.decode(payload)

    def test_plan_keeps_commands_inert(self):
        self.path.write_text(self.header + f"bootstrap:\n  - run: touch {self.root}/should-never-exist\n")
        with patch.object(cli, "Snapshot") as snapshot, contextlib.redirect_stdout(io.StringIO()) as output:
            snapshot.return_value.skipped = []
            cli.run(cli.parser().parse_args(["plan", str(self.path)]), None)
        self.assertFalse((self.root / "should-never-exist").exists())
        self.assertNotIn("should-never-exist", output.getvalue())

    def test_guest_tools_are_opt_in(self):
        for enabled in (True, False):
            cmd = guest.command(enabled, ())
            self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Glob,Grep" + (",Bash" if enabled else ""))
            self.assertIn("--restricted", cmd)
            self.assertIn("--strict-mcp-config", cmd)
            self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "manual")
            self.assertNotIn("--allowedTools", cmd)
            self.assertNotIn("--dangerously-skip-permissions", cmd)

    def test_configuration_handoff(self):
        client = Channel([(b"B", b"")])
        with contextlib.redirect_stdout(io.StringIO()):
            native.configure(client, self.profile, True)
        self.assertEqual(client.timeout, 15)
        _, payload = wire.receive(client.read_output(), (b"B",))
        packages = self.root / "packages"
        packages.mkdir()
        for name in ("curl", "jq", "pip.whl"):
            (packages / name).touch()
        env = {"PATH": "/usr/bin:/bin"}
        peer = Channel()
        with patch.object(guest, "PACKAGES", packages), patch.object(guest, "HOME", self.root), \
                patch("os.geteuid", return_value=65534), patch("os.getegid", return_value=65534), \
                patch.object(guest, "run_step", return_value=0) as run:
            argv = guest.configure(peer, payload, env)
        self.assertIn("Read,Glob,Grep,Bash", argv)
        self.assertEqual(wire.receive(peer.read_output(), (b"B",)), (b"B", b""))
        self.assertEqual(run.call_args.args[0], self.profile.bootstrap[1][1])
        self.assertEqual(env["PIP_NO_INDEX"], "1")
        self.assertIn("pip.whl", env["PYTHONPATH"])
        self.assertIn(str(self.root / ".local/bin"), env["PATH"])
        for name in ("curl", "jq"):
            self.assertEqual((self.root / ".local/bin" / name).resolve(), packages / name)

    def test_guest_requires_dropped_privileges(self):
        payload = bootstrap.encode(False, (("run", "true"),))
        with patch("os.geteuid", return_value=0), patch.object(guest, "run_step") as run:
            with self.assertRaises(ValueError):
                guest.configure(Channel(), payload, {})
            run.assert_not_called()

    def test_run_step_fails_closed(self):
        with patch.object(guest, "WORK", self.root):
            self.assertEqual(guest.run_step("false | true", {"PATH": "/usr/bin:/bin"}, 2), 1)
            with self.assertRaises(subprocess.TimeoutExpired):
                guest.run_step("sleep 5", {"PATH": "/usr/bin:/bin"}, .05)
        steps = (("run", "false"), ("run", "true"))
        peer = Channel()
        with patch("os.geteuid", return_value=65534), patch("os.getegid", return_value=65534), \
                patch.object(guest, "run_step", return_value=9) as run:
            self.assertIsNone(guest.configure(peer, bootstrap.encode(False, steps), {}))
            run.assert_called_once()
        self.assertEqual(wire.receive(peer.read_output(), (b"E",))[1], b"Bootstrap step 1 exited with status 9")

    def test_legacy_guest_and_failed_bootstrap_never_get_login(self):
        version = (image.VERSION + " (Claude Code)").encode()
        for frames, expected in (
            ([(b"R", version)], "updated Claude"),
            ([(b"R", version + bootstrap.CAPABILITY), (b"E", b"Bootstrap step 2 exited with status 3")], "step 2"),
        ):
            peer = Channel(frames)
            with patch.object(vm, "slot", return_value=contextlib.nullcontext()), \
                    patch.object(vm, "connect", return_value=contextlib.nullcontext(peer)), \
                    patch.object(native, "login") as login, patch.object(native, "interactive") as interactive:
                class Empty:
                    entries = []
                    def blobs(self):
                        return iter(())
                with self.assertRaisesRegex(RuntimeError, expected):
                    native.run(self.profile, Empty(), False, lambda _: None)
                login.assert_not_called()
                interactive.assert_not_called()
        # Old profiles need no extra frame.
        peer = Channel()
        native.configure(peer, replace(self.profile, bash=False, bootstrap=()), False)
        self.assertEqual(peer.output, b"")

    def test_bootstrap_precedes_login_and_proxy(self):
        payload = bootstrap.encode(True, (("run", "true"),))
        peer = Channel([(b"B", payload), (b"M", b"claude-example"), (b"W", b"\0" * 4), (b"C", b"fixture")])
        order = []

        def step(script, env, timeout):
            self.assertFalse(any(key.endswith("_PROXY") for key in env))
            self.assertNotIn("ANTHROPIC_API_KEY", env)
            self.assertLessEqual(timeout, bootstrap.TIMEOUT)
            order.append("bootstrap")
            return 0

        with contextlib.ExitStack() as stack:
            def mock(name, **kwargs):
                return stack.enter_context(patch("blastdoor.host.native_guest." + name, **kwargs))

            mock("ingest", return_value=False)
            for name in ("subprocess.run", "resource.setrlimit", "os.umask", "os.setgroups",
                         "os.setresgid", "os.setresuid", "os.chdir"):
                mock(name)
            mock("os.statvfs").return_value.f_flag = os.ST_RDONLY
            mock("os.geteuid", return_value=65534)
            mock("os.getegid", return_value=65534)
            mock("subprocess.check_output", return_value=(image.VERSION + " (Claude Code)").encode())
            mock("run_step", side_effect=step)
            mock("listener", return_value=contextlib.nullcontext())
            mock("store", side_effect=lambda *_: order.append("login"))
            launch = mock("launch", side_effect=lambda *_: order.append("launch"))
            guest.run(peer)
        self.assertEqual(order, ["bootstrap", "login", "launch"])
        args, env = launch.call_args.args[-2:]
        self.assertIn("Read,Glob,Grep,Bash", args)
        self.assertEqual(env["HTTPS_PROXY"], guest.PROXY)
        response = peer.read_output()
        self.assertTrue(wire.receive(response, (b"R",))[1].endswith(bootstrap.CAPABILITY))
        self.assertEqual(wire.receive(response, (b"B",)), (b"B", b""))

    def test_guest_probe_requires_a_real_denial(self):
        with patch("os.statvfs") as fs, patch("socket.if_nameindex", return_value=[(1, "lo")]), \
                patch.object(guest_check, "HTTPConnection") as connection, contextlib.redirect_stdout(io.StringIO()):
            fs.return_value.f_flag = os.ST_RDONLY
            connection.return_value.getresponse.return_value.status = 403
            guest_check.isolation()
            connection.assert_called_once_with("127.0.0.1", 8585, timeout=3)
            connection.return_value.request.assert_called_once_with("CONNECT", "example.invalid:443")
            connection.return_value.getresponse.return_value.status = 200
            with self.assertRaisesRegex(RuntimeError, "Unexpected"):
                guest_check.isolation()
