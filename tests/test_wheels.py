import contextlib
import hashlib
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

from blastdoor import bootstrap, wheels, wire
from blastdoor.host import guest_deps, native_guest as guest
from blastdoor.project import Entry


def metadata(filename, data):
    return dict(url="https://files.pythonhosted.org/packages/ab/cd/" + "a" * 60 + "/" + filename,
                hash="sha256:" + hashlib.sha256(data).hexdigest(), size=len(data))


class FakeSocket:
    def __init__(self, data=b""):
        self.rx = io.BytesIO(data)
        self.tx = bytearray()
        self.timeout = 15

    def recv(self, n):
        return self.rx.read(min(n, 30))

    def sendall(self, data):
        self.tx.extend(data)

    def settimeout(self, timeout):
        self.timeout = timeout

    def gettimeout(self):
        return self.timeout


class Packages(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(wheels, "CACHE", self.root))
        self.info = metadata("sample-1.0-py3-none-any.whl", b"wheel")

    def test_selection(self):
        info = self.info
        lock = f"""
[[package]]
name = "project"
source = {{editable = "."}}
dependencies = [{{name="windows-only",marker="sys_platform == 'win32'"}}]
[package.dev-dependencies]
dev = [{{name = "sample"}}]

[[package]]
name = "sample"
version = "1.0"
source = {{registry = "https://pypi.org/simple"}}
wheels = [{{ url="{info['url']}", hash="{info['hash']}", size=5 }}]
"""
        class Snapshot:
            entries = [Entry("uv.lock", "fixed", len(lock))]
            commit = "source"
            def git(self, cmd, *args):
                return lock.encode() if cmd == "cat-file" else args[1].encode()

        snapshot = Snapshot()
        with patch.object(wheels, "download") as download:
            self.assertEqual(wheels.plan(snapshot, [("uv", "sync")]), ("", []))
            self.assertEqual(wheels.plan(snapshot, [("uv", "sync sample")]), ("", [wheels.artifact(info)]))
            for requirement in ("sample", "Sample==1.0"):
                steps = bootstrap.parse_script(["  uv pip install " + requirement])
                self.assertEqual(wheels.plan(snapshot, steps), ("", [wheels.artifact(info)]))
            for requirement in ("sample==1.1", "unlocked", "project"):
                with self.assertRaises(ValueError):
                    wheels.plan(snapshot, [("uv", "pip install " + requirement)])
            with self.assertRaisesRegex(ValueError, "locked dev group"):
                wheels.plan(snapshot, [("uv", "sync missing")])
            with self.assertRaisesRegex(ValueError, "Rust inputs"):
                wheels.plan(snapshot, [("uv", "sync"), ("native", "project==1.0 v1.0")])
            download.assert_not_called()

    def test_script_native_project_uses_matching_release_tag(self):
        lock = b'[[package]]\nname = "project"\nsource = {editable = "."}\n'

        class Snapshot:
            entries = [Entry("uv.lock", "fixed", len(lock))]
            commit = "source"
            tag = "v1.2.dev3"
            changed = False

            def git(self, cmd, *args):
                if cmd == "cat-file":
                    return lock
                if cmd == "tag":
                    return self.tag.encode()
                if cmd == "ls-tree":
                    if args[1] == "source":
                        return b"tree"
                    if args[1] == "refs/tags/" + self.tag:
                        return b"changed" if self.changed else b"tree"
                raise AssertionError((cmd, args))

        snapshot = Snapshot()
        steps = bootstrap.parse_script(["  uv pip install project==1.2.0.dev3"])
        item = metadata("project-1.2.0.dev3-cp310-abi3-manylinux_2_17_x86_64.whl", b"binary")
        with patch.object(wheels, "native_files", return_value=[item]) as fetch:
            self.assertEqual(wheels.plan(snapshot, steps), ("project", []))
            fetch.assert_not_called()
            self.assertEqual(wheels.plan(snapshot, steps, fetch=True), ("project", [wheels.artifact(item)]))
            snapshot.changed = True
            with self.assertRaisesRegex(ValueError, "Rust inputs"):
                wheels.plan(snapshot, steps, fetch=True)
            snapshot.tag = "v1.2.dev4"
            with self.assertRaisesRegex(ValueError, "Missing local Git tag"):
                wheels.plan(snapshot, steps, fetch=True)
            fetch.assert_called_once_with("project", "1.2.0.dev3")

    def test_invalid_steps_and_origins(self):
        for steps in ([("native", "package==1 v1")], [("run", "true"), ("uv", "sync")],
                      [("uv", "sync --index-url")], [("uv", "sync"), ("native", "../file==1 v1")]):
            with self.assertRaises(ValueError):
                bootstrap.validate(False, steps)
        for changed in ({"url": "https://other.invalid/example.whl"},
                        {"url": self.info["url"].replace("/ab/", "/../")},
                        {"url": self.info["url"].replace(".org/", ".org.evil/")},
                        {"size": wire.WHEEL_LIMIT + 1}, {"hash": "unpinned"}):
            with self.assertRaises(ValueError):
                wheels.artifact(self.info | changed)

    def test_cache_and_transport(self):
        data = b"x" * 70000
        item = wheels.artifact(metadata("sample-1.0-py3-none-any.whl", data))
        with patch.object(wheels, "download", return_value=data) as download:
            wheels.cache(item)
            wheels.cache(item)
            download.assert_called_once()
        peer = FakeSocket()
        wire.send(peer, b"D")
        wire.send(peer, b"D")
        peer.sendall(hashlib.sha256(data).digest())
        wire.send(peer, b"D")
        host = FakeSocket(peer.tx)
        wheels.negotiate(host)
        wheels.send(host, "sample", [item])
        self.assertEqual(host.timeout, 15)
        self.assertEqual(host.tx[:4], wire.WHEEL_MAGIC)
        receiver = FakeSocket(host.tx[4:])
        inbox = self.root / "inbox"
        self.assertEqual(guest.receive_wheels(receiver, inbox), ("sample", False))
        self.assertEqual((inbox / item.name).read_bytes(), data)
        self.assertEqual(receiver.tx[-32:], hashlib.sha256(data).digest())
        (self.root / item.sha256).write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "verification failed"):
            wheels.cache(item)

    def test_completed_wheels_stream_before_slow_download(self):
        first = wheels.artifact(self.info)
        second = wheels.artifact(metadata("other-2.0-py3-none-any.whl", b"other"))
        (self.root / second.sha256).write_bytes(b"other")
        released = threading.Event()

        def download(*_):
            if not released.wait(timeout=3):
                raise RuntimeError("Progress stalled behind first download")
            return b"wheel"

        class Output(io.StringIO):
            def flush(self):
                if "other==2.0" in self.getvalue():
                    released.set()
                super().flush()

        with patch.object(wheels, "plan", return_value=("", [first, second])), \
                patch.object(wheels, "download", side_effect=download), contextlib.redirect_stdout(Output()) as out:
            self.assertEqual(wheels.prepare(None, ()), ("", [first, second]))
        self.assertIn("1/2  other==2.0", out.getvalue())
        self.assertIn("2/2  sample==1.0", out.getvalue())
        self.assertIn("1 cached, 1 downloaded", out.getvalue())

    def test_uv_progress_protocol(self):
        item = wheels.artifact(self.info)
        (self.root / item.sha256).write_bytes(b"wheel")
        for phases in ((b"R", b"P", b"I"), (b"R", b"R"), (b"\x1b]52;secret",)):
            peer = FakeSocket()
            wire.send(peer, b"D", wire.WHEEL_PROGRESS)
            peer.sendall(bytes.fromhex(item.sha256))
            for phase in phases:
                wire.send(peer, b"P", phase)
            wire.send(peer, b"D")
            host = FakeSocket(peer.tx)
            with contextlib.redirect_stdout(io.StringIO()) as out:
                if len(phases) == 3:
                    wheels.send(host, "", [item])
                    self.assertIn("Finalizing", out.getvalue())
                    self.assertIn("Installed", out.getvalue())
                    receiver = FakeSocket(host.tx)
                    self.assertEqual(guest.receive_wheels(receiver, self.root / "stream"), ("", True))
                else:
                    with self.assertRaisesRegex(ConnectionError, "progress"):
                        wheels.send(host, "", [item])
                    self.assertNotIn("Installed", out.getvalue())
                    self.assertNotIn("secret", out.getvalue())
            self.assertEqual(host.timeout, 15)

    def test_uv_output_never_crosses_the_socket(self):
        peer = FakeSocket()
        fd, writer = os.pipe()
        with os.fdopen(fd, "rb") as pipe:
            with os.fdopen(writer, "wb") as output:
                output.write(b"bogus\nResolved 5 packages in 0.01ms\n + secret==1.0\n"
                             b"Prepared 5 packages in 1ms\x1b]52;\nInstalled 5 packages in 2s\n")
            guest.uv_progress(peer, pipe, time.monotonic() + 2)
        expected = FakeSocket()
        wire.send(expected, b"P", b"R")
        self.assertEqual(peer.tx, expected.tx)

    def test_install_runs_unprivileged_and_requires_readonly_dependencies(self):
        peer = FakeSocket()
        with patch.object(guest, "receive_wheels", return_value=("sample", True)), \
                patch.object(guest.subprocess, "Popen") as install, patch.object(guest, "uv_progress") as progress, \
                patch.object(guest.subprocess, "run") as run, patch("os.statvfs") as fs, \
                patch("shutil.rmtree"):
            install.return_value.__enter__.return_value.wait.return_value = 0
            fs.return_value.f_flag = os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV
            guest.provision(peer)
            mount, seal = run.call_args_list
            self.assertIn("noexec", " ".join(mount.args[0]))
            options = install.call_args.kwargs
            self.assertEqual(options["user"], 65534)
            self.assertEqual(options["group"], 65534)
            self.assertEqual(options["extra_groups"], [])
            self.assertTrue(options["close_fds"])
            self.assertNotIn("HTTPS_PROXY", options["env"])
            self.assertEqual(options["stderr"], subprocess.PIPE)
            progress.assert_called_once()
            self.assertIn("remount,ro,nodev,nosuid,exec", seal.args[0])
            self.assertEqual(wire.receive(FakeSocket(peer.tx), (b"D",)), (b"D", b""))
            for flags in (0, os.ST_NOSUID | os.ST_NODEV, fs.return_value.f_flag | os.ST_NOEXEC):
                fs.return_value.f_flag = flags
                with self.assertRaises(ValueError):
                    guest.provision(FakeSocket())

    def test_native_release_metadata_and_offline_reuse(self):
        import json
        info = metadata("project-1.0-cp310-abi3-manylinux_2_17_x86_64.whl", b"binary")
        response = {"urls": [{"url": info["url"], "digests": {"sha256": info["hash"][7:]},
                              "size": 6, "packagetype": "bdist_wheel", "yanked": False}]}
        with patch.object(wheels, "download", return_value=json.dumps(response).encode()) as download:
            self.assertEqual(wheels.native_files("project", "1.0"), [info])
            self.assertEqual(wheels.native_files("project", "1.0"), [info])
            download.assert_called_once_with("pypi.org", "/pypi/project/1.0/json", 2 << 20)

    def test_guest_rejects_traversal_before_file_creation(self):
        stream = FakeSocket()
        wire.send(stream, b"D")
        stream.sendall(b"\x00\x01")
        wire.send(stream, b"F", b"../outside.whl")
        with self.assertRaises(ValueError):
            guest.receive_wheels(FakeSocket(stream.tx), self.root / "inbox")
        self.assertFalse((self.root / "outside.whl").exists())

    def test_legacy_guest_fails_before_upload(self):
        peer = FakeSocket()
        wire.send(peer, b"E")
        with self.assertRaisesRegex(RuntimeError, "blastdoor bootstrap"):
            wheels.negotiate(FakeSocket(peer.tx))

    def test_real_offline_uv_and_source_overlay(self):
        uv = shutil.which("uv")
        if not uv:
            self.skipTest("uv unavailable")
        # Package a local CPython extension under its own name for an import test.
        extension = Path(subprocess.check_output(
            ["/usr/bin/python3", "-I", "-c", "import mmap; print(mmap.__file__)"], text=True).strip())
        inbox = self.root / "inbox"
        inbox.mkdir()
        with zipfile.ZipFile(inbox / "mmap-1.0-py3-none-any.whl", "w") as whl:
            whl.writestr("mmap/__init__.py", "raise AssertionError('stale Python code')")
            whl.write(extension, "mmap/" + extension.name)
            whl.writestr("mmap-1.0.dist-info/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            whl.writestr("mmap-1.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: mmap\nVersion: 1.0\n")
            whl.writestr("mmap-1.0.dist-info/RECORD", "".join(f"{n},,\n" for n in whl.namelist()))
        target = self.root / "deps"
        target.mkdir()
        workspace = self.root / "workspace"
        (workspace / "mmap").mkdir(parents=True)
        (workspace / "mmap/__init__.py").write_text("from .mmap import PAGESIZE\nsource = 'snapshot'")
        # Verify the real uv output with the guest's non-TTY progress parser.
        peer = FakeSocket()
        fd, writer = os.pipe()
        run = subprocess.run
        with os.fdopen(fd, "rb") as pipe:
            with os.fdopen(writer, "wb") as output, patch.object(
                guest_deps.subprocess, "run", side_effect=lambda *a, **kw: run(*a, **kw, stderr=output)
            ):
                guest_deps.install(target, inbox, uv, "/usr/bin/python3")
            guest.uv_progress(peer, pipe, time.monotonic() + 2)
        expected = FakeSocket()
        for code in (b"R", b"P", b"I"):
            wire.send(expected, b"P", code)
        self.assertEqual(peer.tx, expected.tx)
        guest_deps.overlay(target, workspace, "mmap")
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": str(target), "PYTHONSAFEPATH": "1"}
        subprocess.run(["/usr/bin/python3", "-B", "-c",
                        "import mmap; assert mmap.source == 'snapshot' and mmap.PAGESIZE > 0"],
                       cwd="/", env=env, check=True)
