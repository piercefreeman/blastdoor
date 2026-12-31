import contextlib
import hashlib
import io
import os
from pathlib import Path
import socket
import ssl
import stat
import struct
import tempfile
import unittest
from unittest.mock import call, patch

from blastdoor import image, native, vm, wire
from blastdoor.host import native_guest as guest
from blastdoor.project import Entry, excluded, load


class Channel:
    def __init__(self, data=b"", chunk=4096):
        self.rx = io.BytesIO(data)
        self.tx = bytearray()
        self.chunk = chunk

    def sendall(self, data):
        self.tx.extend(data)

    def recv(self, n):
        return self.rx.read(min(n, self.chunk))


def clienthello(domain):
    outbound = ssl.MemoryBIO()
    client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).wrap_bio(
        ssl.MemoryBIO(), outbound, server_hostname=domain)
    try:
        client.do_handshake()
    except ssl.SSLWantReadError:
        return outbound.read()


class Fixture:
    entries = [Entry("src/readme", "oid", 3)]

    def blobs(self):
        yield b"abc"


class NativeTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.conf = self.root / "test.yml"
        self.conf.write_text("name: example\nsource: .\nruntime: claude-code\n")
        self.home = self.root / "home"
        self.home.mkdir()
        self.dummy = self.home / ".claude" / ".credentials.json"
        self.dummy.parent.mkdir(mode=0o700)
        self.dummy.write_bytes(b'{"fixture":"synthetic"}')
        self.dummy.chmod(0o600)

    def test_native_command_policy(self):
        # These CLI switches directly control the guest's command picker and tool access.
        argv = guest.COMMAND
        self.assertNotIn("--disable-slash-commands", argv)
        self.assertIn("--restricted", argv)
        self.assertIn("--strict-mcp-config", argv)
        self.assertEqual(argv[argv.index("--tools") + 1], "Read,Glob,Grep")
        self.assertEqual(argv[argv.index("--setting-sources") + 1], "user")
        self.assertTrue(excluded(".claude/commands/project.md"))
        self.assertTrue(excluded(".claude/skills/something/SKILL.md"))

    def test_profile(self):
        self.assertEqual(load(self.conf).runtime, "claude-code")
        for key in ("credentials: /etc/passwd", "max_requests: 1", "proxy: my.host", "token: abc"):
            with self.conf.open("a") as f:
                f.write(key + "\n")
            with self.assertRaises(ValueError):
                load(self.conf)
        for path in (".credentials.json", ".claude/x", ".claude.json", "nested/.mcp.json"):
            self.assertTrue(excluded(path))

    def test_secret_copy_is_private_and_one_way(self):
        data = native.login(self.home)
        dest = self.root / "dest"
        dest.mkdir()
        guest.store(dest, data)
        self.assertEqual(set(data), {0})
        target = dest / ".claude" / ".credentials.json"
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(self.dummy.read_bytes(), target.read_bytes())
        target.write_text("rotated")
        self.assertNotIn(b"rotated", self.dummy.read_bytes())
        with self.assertRaises(FileExistsError):
            guest.store(dest, bytearray(b"next"))

    def test_secret_rejects_unsafe_files(self):
        self.dummy.chmod(0o644)
        with self.assertRaises(PermissionError):
            native.login(self.home)
        self.dummy.chmod(0o600)
        os.link(self.dummy, self.root / "other")
        with self.assertRaises(PermissionError):
            native.login(self.home)
        self.dummy.unlink()
        self.dummy.symlink_to(self.root / "other")
        with self.assertRaises(OSError):
            native.login(self.home)

    def test_no_secret_on_test(self):
        peer = Channel(hashlib.sha256(b"abc").digest())
        wire.send(peer, b"R", (image.VERSION + " (Claude Code)").encode())
        wire.send(peer, b"X", b"\0")
        peer.rx = io.BytesIO(peer.rx.read() + peer.tx)
        peer.tx.clear()
        with patch("blastdoor.vm.slot", return_value=contextlib.nullcontext()), patch(
            "blastdoor.vm.connect", return_value=contextlib.nullcontext(peer)
        ), patch("blastdoor.native.login") as login, patch("blastdoor.native.outbound") as net:
            native.run(load(self.conf), Fixture(), True, lambda msg: None)
            login.assert_not_called()
            net.assert_not_called()
        dest = self.root / "dest"
        dest.mkdir()
        conn = Channel(peer.tx, chunk=2)
        guest.ingest(conn, dest)
        self.assertEqual(wire.receive(conn, (b"T",)), (b"T", b""))
        self.assertEqual((dest / "src/readme").read_bytes(), b"abc")
        self.assertEqual(conn.tx, hashlib.sha256(b"abc").digest())

    def test_second_service_routes_control_and_relay_together(self):
        unit = vm.Service("claude-code", 2).unit
        control = Channel()
        wire.send(control, b"N")
        wire.send(control, b"X", b"\0")
        control.rx = io.BytesIO(control.tx)
        control.tx.clear()
        with contextlib.ExitStack() as stack:
            def mock(name, **kwargs):
                return stack.enter_context(patch("blastdoor.native." + name, **kwargs))

            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            mock("sys.stdin.isatty", return_value=True)
            mock("sys.stdout.isatty", return_value=True)
            mock("termios.tcgetattr")
            mock("termios.tcsetattr")
            mock("tty.setraw")
            mock("dimensions", return_value=b"\0" * 4)
            mock("login", return_value=bytearray(b"dummy"))
            mock("select.select", return_value=([control], [], []))
            mock("upload")
            lock = mock("vm.slot", return_value=contextlib.nullcontext())
            connect = mock("vm.connect", side_effect=[contextlib.nullcontext(control), ConnectionError()])
            thread = mock("threading.Thread")
            native.run(load(self.conf), Fixture(), False, lambda msg: None, unit=unit)
            lock.assert_called_once_with(unit)
            # Run the requested relay synchronously and stop before any network access.
            kwargs = thread.call_args.kwargs
            kwargs["target"](*kwargs["args"])
            self.assertEqual(connect.call_args_list,
                             [call(unit, 4050, wire.HELLO), call(unit, 4051, wire.TUNNEL)])

    def test_no_traversal(self):
        for name in (b"../foo", b"/abs", b"./bad", b"x//z", b"x/../../foo"):
            with self.assertRaises(ValueError):
                guest.ingest(Channel(struct.pack("!IHI", 1, len(name), 0) + name), self.root)

    def test_clienthello_filter(self):
        for host in ("api.anthropic.com", "platform.claude.com"):
            hello = clienthello(host)
            self.assertEqual(native.tls_destination(Channel(hello, 7)), (host, hello))
        for host in ("localhost", "api.anthropic.com.example.org", "127.0.0.1", "claude.ai"):
            with self.assertRaises(ValueError):
                native.tls_destination(Channel(clienthello(host)))

    @patch("socket.socket")
    @patch("socket.getaddrinfo")
    def test_private_address_denied(self, dns, sock):
        for addr in ("127.0.0.1", "10.0.0.1", "169.254.169.254", "::1", "fd00::1"):
            dns.return_value = [(socket.AF_INET, 1, 6, "", (addr, 443))]
            with self.assertRaises(ConnectionError):
                native.outbound("api.anthropic.com")
        sock.assert_not_called()

    def test_connect_filter(self):
        guest.connect_request(Channel(b"CONNECT platform.claude.com:443 HTTP/1.1\r\n\r\n"))
        for dest in (b"localhost:443", b"api.anthropic.com:80", b"api.anthropic.com.evil:443"):
            with self.assertRaises(ValueError):
                guest.connect_request(Channel(b"CONNECT " + dest + b" HTTP/1.1\r\n\r\n"))

    def test_terminal_control_filter(self):
        s = native.Screen()
        self.assertEqual(s.render(b"\x1b[3"), "")
        self.assertEqual(s.render(b"1mhello"), "\x1b[31mhello")
        self.assertEqual(s.render(b"\x1b]52;c;payload\x07\x1b[6n"), "")

    def test_title_never_overwrites_the_prompt(self):
        prefix = "❯ \x1b[2m"
        suggestion = "Check the routes\x1b[0m"
        for end in ("\x07", "\x1b\\"):
            data = (prefix + "\x1b]0;◐ Example project access confirmation" + end + suggestion).encode()
            for split in range(len(data) + 1):
                with self.subTest(end=end, split=split):
                    screen = native.Screen()
                    result = screen.render(data[:split]) + screen.render(data[split:])
                    self.assertEqual(result, prefix + suggestion)

    def test_control_strings_are_discarded_across_frames(self):
        for start in (b"\x1b]", b"\x1bP", b"\x1b_", b"\x1b^", b"\x1bX", b"\x1bk",
                      b"\xc2\x9d", b"\x9d"):
            with self.subTest(start=start):
                screen = native.Screen()
                self.assertEqual(screen.render(b"before" + start), "before")
                self.assertEqual(screen.render(b"x" * 65536 + b"\x1b[2Jhidden\x1b"), "")
                self.assertEqual(screen.render(b"\\after"), "after")
        screen = native.Screen()
        link = b"\x1b]8;;https://example.invalid\x1b\\label\x1b]8;;\x1b\\"
        self.assertEqual("".join(screen.render(bytes([b])) for b in link), "label")

    def test_control_cancellation_and_real_text(self):
        screen = native.Screen()
        self.assertEqual(screen.render(b"\x1b]2;title\xc2\x9c0;real text"), "0;real text")
        self.assertEqual(screen.render(b"\x1b]2;title\x18next\x1bPdata\x1adone"), "nextdone")
        self.assertEqual(screen.render(b"\x1b[?25l\x1b[2K\r\x1b[?25h"), "\x1b[?25l\x1b[2K\r\x1b[?25h")
        self.assertEqual(screen.render(b"\x1b[" + b"1" * 300 + b"mvisible"), "visible")

    def test_native_selection_and_bracketed_paste(self):
        self.assertEqual(guest.ENV["CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN"], "1")
        screen = native.Screen()
        output = (b"\x1b[?1000h\x1b[?1002h\x1b[?1003h\x1b[?1006h\x1b[?1004h"
                  b"\x1b]52;c;clipboard\x07\x1b[3J\x1b[03J\x1b[?2004hprompt\x1b[?2004l")
        self.assertEqual("".join(screen.render(bytes([b])) for b in output),
                         "\x1b[?2004hprompt\x1b[?2004l")

    def test_oversize(self):
        with self.assertRaises(ConnectionError):
            wire.receive(Channel(wire.HEADER.pack(b"C", wire.LIMIT + 1)), (b"C",))
