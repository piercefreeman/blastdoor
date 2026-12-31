import contextlib
import io
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from blastdoor import cli, sessions, ui, vm
from blastdoor.host import admin


class Terminal(io.StringIO):
    def isatty(self):
        return True


class CliOutput(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, TERM="xterm-256color", COLUMNS="100"))
        os.environ.pop("NO_COLOR", None)

    def test_color_follows_each_stream(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(Terminal()) as err:
            ui.done("Started", "example")
            ui.error("failed")
        self.assertEqual(out.getvalue(), "Started example\n")
        self.assertIn("\033[1;31merror:\033[0m failed", err.getvalue())
        with contextlib.redirect_stdout(Terminal()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            ui.command("blastdoor attach example")
            ui.error("failed")
        self.assertIn("\033[36mblastdoor attach example\033[0m", out.getvalue())
        self.assertEqual(err.getvalue(), "error: failed\n")

    def test_plain_terminals(self):
        for setting in ({"NO_COLOR": "1"}, {"NO_COLOR": ""}, {"TERM": "dumb"}):
            with patch.dict(os.environ, setting), contextlib.redirect_stdout(Terminal()) as out:
                cli.parser().print_help()
                ui.done("Prepared", "kit")
                ui.command("blastdoor bootstrap")
                self.assertNotIn("\033", out.getvalue())
                self.assertEqual(sessions.environment()["NO_COLOR"], "1")

    def test_subcommand_usage_and_errors(self):
        with contextlib.redirect_stdout(Terminal()) as out, self.assertRaises(SystemExit) as stop:
            cli.parser().parse_args(["bootstrap", "--help"])
        self.assertEqual(stop.exception.code, 0)
        self.assertIn("blastdoor bootstrap ", out.getvalue())
        self.assertNotIn("--emit", out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as stop:
            cli.parser().parse_args(["run"])
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("blastdoor run --help", err.getvalue())
        self.assertNotIn("\033", err.getvalue())

    def test_table_alignment_and_narrow_terminal(self):
        rows = [sessions.Session(vm.READER, "short", 0, False),
                sessions.Session(vm.CLAUDE, "longer-name", 0, True)]
        self.enterContext(patch.object(sessions, "current", return_value=rows))
        self.enterContext(patch("time.time", return_value=125))
        with contextlib.redirect_stdout(io.StringIO()) as plain:
            sessions.listing()
        with contextlib.redirect_stdout(Terminal()) as colored:
            sessions.listing()
        self.assertIn("\033", colored.getvalue())
        self.assertEqual(re.sub(r"\033\[[0-9;]+m", "", colored.getvalue()), plain.getvalue())
        with patch.dict(os.environ, COLUMNS="50", NO_COLOR="1"), contextlib.redirect_stdout(Terminal()) as narrow:
            sessions.listing()
        self.assertIn("\n  blastdoor attach longer-name\n", narrow.getvalue())
        self.assertTrue(all(len(line) <= 50 for line in narrow.getvalue().splitlines()))

    def test_real_reader_binary_stream(self):
        # Even with color enabled, the root helper must see only the wire format.
        if not vm.KERNEL.is_file() or os.geteuid() == 0:
            self.skipTest("requires a regular account on the configured Firecracker host")
        result = subprocess.run([sys.executable, "-c", "from blastdoor.cli import main; raise SystemExit(main())",
                                 "bootstrap", "--emit", "--reader"],
                                capture_output=True, check=True)
        unit, files = admin.render(vm.templates(), False, 1)
        with tempfile.TemporaryDirectory() as stage:
            digest = admin.receive(io.BytesIO(result.stdout), Path(stage), unit, files, vm.PIN)
        self.assertEqual(result.stdout[8:40].hex(), digest)
