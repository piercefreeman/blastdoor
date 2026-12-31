"""Presentation for the local CLI. Keep protocols, saved state and guest I/O plain."""
import argparse
from contextvars import ContextVar
import shutil
import sys
import textwrap

from .host.admin import done, error, paint

startup_sink = ContextVar("startup_sink", default=None)


def stage(verb, message, start=None):
    """Only host-generated installation events may cross the launcher pipe."""
    sink = startup_sink.get()
    if sink is not None:
        sink((verb, message, start))
    elif start is not None:
        done(verb, message, start)
    elif verb in ("Cached", "Downloaded"):
        print(paint(f"  {verb:<11}", "dim"), message, flush=True)
    else:
        progress(verb, message)


def display(text):
    # Do not let files, arguments or responses emit controls or bidi overrides.
    return "".join(c if c.isprintable() or c in "\n\t" else f"\\u{ord(c):04x}" for c in text)


def progress(verb, message):
    print(paint(verb, "dim"), message, flush=True)


def note(message):
    print(paint("  " + message, "dim"), flush=True)


def command(text):
    # A command must stay a single, directly pasteable line.
    print(paint(text, "command"), flush=True)


def field(label, value):
    prefix = f"  {label:<10}"
    value = str(value)
    width = shutil.get_terminal_size().columns - len(prefix)
    if sys.stdout.isatty() and width >= 30 and len(value) > width:
        value = textwrap.fill(value, width, break_long_words=False, break_on_hyphens=False,
                              replace_whitespace=False).replace("\n", "\n" + " " * len(prefix))
    print(paint(prefix, "dim") + value)


def size(count):
    if count < 1024:
        return f"{count} B"
    if count < 1024**2:
        return f"{count / 1024:.1f} KiB"
    return f"{count / 1024**2:.1f} MiB"


class Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        if sys.version_info >= (3, 14):
            kwargs["color"] = False
        super().__init__(*args, **kwargs)

    def error(self, message):
        error(display(message))
        print("  Run", paint(f"{self.prog} --help", "command", sys.stderr), "for usage.", file=sys.stderr)
        self.exit(2)

    def format_help(self):
        # Style after argparse measures and wraps the columns.
        lines = super().format_help().splitlines()
        for index, line in enumerate(lines):
            if line.startswith("usage: "):
                lines[index] = paint("Usage:", "bold") + line[6:]
            elif line.endswith(":") and not line.startswith(" "):
                lines[index] = paint(line[0].upper() + line[1:], "bold")
        if "  COMMAND" in lines:
            pos = lines.index("  COMMAND")
            lines[pos:] = [line.removeprefix("  ") for line in lines[pos + 1:]]
        return "\n".join(lines) + "\n"
