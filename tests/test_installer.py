import contextlib
import io
from pathlib import Path
import runpy
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from blastdoor import cli, installer, vm
from blastdoor.host import admin


class HostBootstrapTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.user = SimpleNamespace(pw_name="example", pw_uid=1001, pw_gid=1001, pw_dir=str(self.root))
        self.enterContext(patch.object(admin, "ADMIN", self.root / "blastdoor"))
        self.enterContext(patch("pwd.getpwuid", return_value=self.user))
        self.args = cli.parser().parse_args

    def stream(self, service=vm.CLAUDE):
        source = self.root / "source"
        source.mkdir(exist_ok=True)
        image = b"synthetic guest"
        (source / "initramfs.cpio.gz").write_bytes(image)
        with contextlib.redirect_stdout(io.StringIO()):
            _, checks = vm.finish_kit(source, service)
        return len(image).to_bytes(8, "big") + bytes.fromhex(admin.kit_digest(checks)) + image

    def test_root_helper_is_self_contained(self):
        with patch("subprocess.run") as run, contextlib.redirect_stdout(io.StringIO()) as output:
            cli.run(self.args(["bootstrap"]), None)
            run.assert_not_called()
        path = self.root / ".local/share/blastdoor/admin.py"
        self.assertIn(vm.digest(path.read_bytes()), output.getvalue())
        self.assertTrue(output.getvalue().endswith("\nblastdoor bootstrap\n"))
        namespace = runpy.run_path(str(path))
        name, uid, kernel, templates = namespace["BINDING"]
        self.assertEqual((name, uid, kernel), ("example", 1001, vm.PIN))
        self.assertEqual(set(templates), {"blastdoor.service", "config.json", "install.sh"})
        self.assertNotIn(".credentials.json", path.read_text())
        result = subprocess.run(["/usr/bin/python3", "-ISB", path, "bootstrap"], cwd=self.root,
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("root-owned", result.stderr)

    def test_activation_verifies_the_staged_copy(self):
        path = self.root / "source file"
        path.write_bytes(b"trusted helper")
        line = installer.activation(path, vm.digest(path.read_bytes()))
        line = line.replace("mktemp /root/", f"mktemp {self.root}/")
        path.write_bytes(b"different contents")
        result = subprocess.run(["/bin/bash", "-c", line], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(admin.ADMIN.exists())
        path.write_bytes(b"trusted helper")
        subprocess.run(["/bin/bash", "-c", line], capture_output=True, check=True)
        self.assertEqual(admin.ADMIN.read_bytes(), path.read_bytes())
        self.assertEqual(admin.ADMIN.stat().st_mode & 0o777, 0o744)

    def test_approved_helper_needs_only_short_command(self):
        with patch.object(installer, "approved", return_value=True), patch.object(
            installer, "save_helper"
        ) as save, contextlib.redirect_stdout(io.StringIO()) as output:
            cli.run(self.args(["bootstrap", "--reader", "--slot", "2"]), None)
            save.assert_not_called()
            self.assertIn("\nblastdoor bootstrap --reader --slot 2\n", output.getvalue())

    def test_explicit_sudo_uses_verified_helper(self):
        with patch("subprocess.run") as run:
            cli.run(self.args(["bootstrap", "--sudo"]), None)
            stage, install = run.call_args_list
            self.assertIn("sha256sum -c", stage.args[0][-1])
            self.assertEqual(install.args[0], ["/usr/bin/sudo", "--", str(admin.ADMIN), "bootstrap"])
            self.assertTrue(all(c.kwargs["check"] for c in (stage, install)))
        with patch("subprocess.run", side_effect=subprocess.CalledProcessError(1, ["sudo"])) as failed:
            with self.assertRaises(subprocess.CalledProcessError):
                cli.run(self.args(["bootstrap", "--sudo"]), None)
            failed.assert_called_once()

    def test_refuses_unsafe_existing_helper(self):
        admin.ADMIN.symlink_to(self.root / "elsewhere")
        with self.assertRaises(PermissionError):
            installer.approved(b"no")

    def test_round_trip_with_approved_templates(self):
        for service in (vm.CLAUDE, vm.READER, vm.Service("claude-code", 2), vm.Service("reader", 3)):
            unit, files = admin.render(vm.templates(), service.runtime == "claude-code", service.number)
            stage = self.root / service.unit
            stage.mkdir()
            stream = self.stream(service)
            digest = admin.receive(io.BytesIO(stream), stage, unit, files, vm.PIN)
            self.assertEqual(digest, stream[8:40].hex())
            for name in ("install.sh", service.unit, "config.json", "initramfs.cpio.gz", "SHA256SUMS"):
                self.assertEqual((stage / name).read_bytes(), (self.root / "source" / name).read_bytes())
            self.assertEqual((stage / "install.sh").read_bytes(), files["install.sh"])

    def test_rejects_changed_inputs_and_wrong_slot(self):
        data = self.stream()
        unit, files = admin.render(vm.templates(), True, 1)
        for index, stream in enumerate((b"", b"\xff" * 40, data[:39], data[:-1], data + b"extra",
                                        data[:-1] + b"x", self.stream(vm.READER),
                                        self.stream(vm.Service("claude-code", 2)))):
            stage = self.root / str(index)
            stage.mkdir()
            with self.assertRaises(ValueError):
                admin.receive(io.BytesIO(stream), stage, unit, files, vm.PIN)
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            admin.receive(io.BytesIO(data), self.root, unit, files, "a" * 64)

    def test_builder_privileges_and_clean_environment(self):
        unit, files = admin.render(vm.templates(), True, 1)
        stream = self.stream()
        with patch("subprocess.Popen") as command, patch("signal.alarm"):
            child = command.return_value.__enter__.return_value
            child.stdout = io.BytesIO(stream)
            child.wait.return_value = 0
            admin.build(self.user, False, 1, self.root, unit, files, vm.PIN)
        options = command.call_args.kwargs
        self.assertEqual((options["user"], options["group"], options["extra_groups"]), (1001, 1001, []))
        self.assertTrue(options["start_new_session"])
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(set(options["env"]), {"PATH", "LC_ALL", "HOME", "USER", "LOGNAME"})

    def test_refuses_running_vm_and_account_change(self):
        binding = ("example", 1001, vm.PIN, vm.templates())
        with patch("pwd.getpwnam", return_value=self.user), tempfile.TemporaryFile() as lock, \
                patch("builtins.open", return_value=lock), patch("subprocess.check_output", return_value="active\n"), \
                patch.object(admin, "build") as build:
            with self.assertRaisesRegex(RuntimeError, "active"):
                admin.bootstrap(binding, False, 1)
            self.user.pw_uid = 0
            with self.assertRaisesRegex(ValueError, "account has changed"):
                admin.bootstrap(binding, False, 1)
            build.assert_not_called()

    def test_check_is_unprivileged(self):
        with patch.object(installer, "builder") as build, patch("subprocess.run") as run, \
                contextlib.redirect_stdout(io.StringIO()):
            cli.run(self.args(["bootstrap", "--reader", "--slot", "3", "--check"]), None)
            build.assert_called_once_with(vm.Service("reader", 3))
            run.assert_not_called()

    def test_root_progress_reports_success_only_after_install(self):
        binding = ("example", 1001, vm.PIN, vm.templates())
        for success in (True, False):
            with patch("pwd.getpwnam", return_value=self.user), tempfile.TemporaryFile() as lock, \
                    patch("builtins.open", return_value=lock), patch("subprocess.check_output", return_value="inactive\n"), \
                    patch("tempfile.TemporaryDirectory", return_value=contextlib.nullcontext(str(self.root))), \
                    patch.object(admin, "build", return_value="a" * 64), patch("subprocess.run") as run, \
                    contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                if success:
                    admin.bootstrap(binding, False, 1)
                    self.assertIn("Installed blastdoor-claude.service for example", out.getvalue())
                else:
                    run.side_effect = subprocess.CalledProcessError(1, ["bash"], output=b"vmlinux: FAILED\n")
                    with self.assertRaises(subprocess.CalledProcessError):
                        admin.bootstrap(binding, False, 1)
                    self.assertIn("vmlinux: FAILED", err.getvalue())
                    self.assertNotIn("Installed", out.getvalue())
                self.assertIn("a" * 64, out.getvalue())
                self.assertTrue(run.call_args.kwargs["check"])
