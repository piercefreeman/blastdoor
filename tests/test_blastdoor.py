import contextlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from blastdoor import chat, vm
from blastdoor.project import Snapshot, load, MAX_BYTES


class PipeTransport:
    """Exercise the compiled reader without a kernel or network."""
    def __init__(self, proc):
        self.proc = proc

    def recv(self, n):
        return self.proc.stdout.read(n)

    def sendall(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()


class Blastdoor(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.work.cleanup)
        cls.root = Path(cls.work.name)
        cls.exe = cls.root / "test-reader"
        subprocess.run(["gcc", "-O2", "-static-pie", "-Wall", "-Wextra", "-Werror", "-DBLASTDOOR_TEST",
                        "-fstack-protector-strong", "-D_FORTIFY_SOURCE=3", vm.HOST / "guest.c", "-o", cls.exe], check=True)
        cls.repo = cls.root / "repo"
        cls.repo.mkdir()
        def git(*args):
            subprocess.run(["git", *args], check=True, cwd=cls.repo, stdout=subprocess.DEVNULL)
        git("init", "-q")
        (cls.repo / "a").write_text("original")
        (cls.repo / "link").symlink_to("/etc/passwd")
        (cls.repo / ".env").write_text("fake token")
        (cls.repo / "src").mkdir()
        (cls.repo / "src/readme").write_text("sample")
        (cls.repo / "src/binary").write_bytes(b"\x00")
        git("add", ".")
        git("-c", "user.name=Tests", "-c", "user.email=tests@example.invalid", "commit", "-qm", "Fixture")
        (cls.repo / "a").write_text("local edits")
        (cls.repo / "untracked").write_text("private")

    def setUp(self):
        self.path = self.root / "profile.yml"
        self.path.write_text("name: demo\nsource: repo\nmax_requests: 1\n")
        self.profile = load(self.path)
        self.snapshot = Snapshot(self.profile)

    @contextlib.contextmanager
    def guest(self):
        with subprocess.Popen([self.exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            pipe = PipeTransport(proc)
            self.assertEqual(vm.exact(pipe, len(vm.HELLO)), vm.HELLO)
            try:
                yield pipe
            finally:
                proc.stdin.close()
                proc.wait(timeout=3)

    def test_scope(self):
        self.path.write_text("name: demo\nsource: repo\nscope: src  # narrow\n")
        self.assertEqual([x.path for x in Snapshot(load(self.path)).entries], ["src/binary", "src/readme"])

    def test_session_duration(self):
        for runtime in ("reader", "claude-code"):
            base = f"name: demo\nsource: repo\nruntime: {runtime}\n"
            self.path.write_text(base)
            self.assertEqual(load(self.path).minutes, 30)
            for minutes in (1, 60, 61, 480, 1440):
                self.path.write_text(base + f"minutes: {minutes}\n")
                self.assertEqual(load(self.path).minutes, minutes)
            for invalid in ("0", "-1", "0.5", "unlimited", "999999999"):
                self.path.write_text(base + f"minutes: {invalid}\n")
                with self.assertRaises(ValueError):
                    load(self.path)

    def test_unsafe_config(self):
        original = self.path.read_text()
        for suffix in ("minutes: 0", "network: on", "name: other", "scope: ../private",
                       "model: https://evil.invalid", "source: !include /etc/passwd", "key: token"):
            self.path.write_text(original + suffix)
            with self.assertRaises(ValueError, msg=suffix):
                load(self.path)

    def test_round_trip(self):
        self.assertEqual(self.snapshot.skipped, [".env", "link"])
        with self.guest() as pipe:
            r = vm.Reader(pipe, self.snapshot)
            self.assertEqual([r.read(i) for i in range(len(r.entries))], [b"original", b"\0", b"sample"])
            with self.assertRaises(ValueError):
                r.read(-1)
            pipe.sendall(vm.U32.pack(0xffffffff))
        self.assertEqual(pipe.proc.returncode, 0)

    def test_reader_rejects_bad_frames(self):
        for frame in ([0], [10001], [1, MAX_BYTES + 1], [1, 0, 1]):
            with self.guest() as pipe:
                pipe.sendall(b"".join(map(vm.U32.pack, frame)))
            self.assertEqual(pipe.proc.returncode, 111)

    def test_response_integrity(self):
        with self.guest() as pipe:
            r = vm.Reader(pipe, self.snapshot)
            r.hashes[0] = "bad"
            with self.assertRaises(ConnectionError):
                r.read(0)

    @patch("blastdoor.chat.request")
    def test_manual_only(self, request):
        request.return_value = ("answer", 123, 45, "end_turn")
        with self.guest() as pipe:
            c = chat.Chat(self.profile, vm.Reader(pipe, self.snapshot), "secret")
            self.assertEqual(c.local("/show a"), "original")
            with self.assertRaises(ValueError):
                c.local("/attach src/binary")
            with self.assertRaises(ValueError):
                c.local("/show /etc/passwd")
            c.local("/attach 1")
            self.assertFalse(request.called)
            self.assertEqual(c.send("hello"), "answer")
            key, body = request.call_args.args
            self.assertEqual(key, "secret")
            self.assertIn(b"original", body)
            for hidden in (b"secret", b"sample", b"fake token", b"untracked"):
                self.assertNotIn(hidden, body)
            self.assertNotIn("tools", json.loads(body))
            self.assertIn("123 out 45", c.stats())
            c.local("/clear")
            self.assertFalse(c.messages)
            with self.assertRaises(ValueError):
                c.send("over limit")
            request.assert_called_once()

    @patch("blastdoor.chat.HTTPSConnection")
    def test_no_redirect_or_retry(self, conn):
        conn.return_value.getresponse.return_value.status = 307
        with self.assertRaises(ValueError):
            chat.request("example", b"{}")
        self.assertEqual(conn.call_args.args[0], "api.anthropic.com")
        conn.return_value.request.assert_called_once()
        conn.return_value.close.assert_called_once()

    def test_terminal_escapes(self):
        self.assertNotIn("\x1b", chat.display("hi\x1b]52;test\x07"))
        self.assertNotIn("\u202e", chat.display("\u202e"))

    def test_stop_on_handshake_failure(self):
        with patch("blastdoor.vm.RUNTIME", self.root), patch("blastdoor.vm.system") as system, patch("blastdoor.vm.status", return_value={
                "LoadState": "loaded", "ActiveState": "inactive"}), patch("blastdoor.vm.connect", side_effect=ConnectionError):
            with self.assertRaises(ConnectionError):
                with vm.session(self.snapshot):
                    self.fail("Unexpected session")
        self.assertEqual([c.args[0] for c in system.call_args_list], ["start", "stop"])


if __name__ == "__main__":
    unittest.main()
