"""The shared, bounded profile format. Only the microVM executes steps."""
import json
import re

CAPABILITY = b"\nbootstrap-v2"
PACKAGES = ("python", "python3", "curl", "jq")
TIMEOUT = 30
REQUIREMENT = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}(?:==[0-9][0-9a-z.]{0,39})?"
PIP_INSTALL = re.compile(rf"pip install(?: {REQUIREMENT})+")


def parse_script(lines):
    """Remove only the YAML block indentation. Keep comments and heredocs intact."""
    indent = next((len(line) - len(line.lstrip(" ")) for line in lines if line.strip()), 0)
    if not indent or any(line.strip() and not line.startswith(" " * indent) for line in lines):
        raise ValueError("Indent the whole bootstrap script under bootstrap: |")
    body = [line[indent:] for line in lines]
    start = next((i for i, line in enumerate(body) if line.strip() and not line.lstrip().startswith("#")), None)
    if start is None:
        raise ValueError("Empty bootstrap script")

    # Recognize only a literal first command. Never scan arbitrary Bash for
    # packages (a string, comment, here-document or dead branch could match).
    end = start
    first = body[end]
    while first.endswith("\\") and end + 1 < len(body):
        end += 1
        first = first[:-1] + body[end]
    command = re.sub(r"[ \t]+", " ", first.strip(" \t"))
    steps = []
    if command.startswith("uv ") and PIP_INSTALL.fullmatch(command[3:]):
        steps.append(("uv", command[3:]))
        body = body[end + 1:]
    if any(line.strip() and not line.lstrip().startswith("#") for line in body):
        steps.append(("script", "\n".join(body) + "\n"))
    return steps


def validate(bash, steps):
    if type(bash) is not bool or not isinstance(steps, (list, tuple)) or len(steps) > 16:
        raise ValueError("Expected bash: true or false and at most 16 bootstrap steps")
    for index, step in enumerate(steps):
        if not isinstance(step, (list, tuple)) or len(step) != 2:
            raise ValueError("Invalid bootstrap step")
        op, value = step
        if op == "script":
            if (not isinstance(value, str) or not value.strip() or len(value.encode()) > 8192
                    or any(c not in "\n\t" and not c.isprintable() for c in value)):
                raise ValueError("Expected a Bash script of at most 8 KiB without control characters")
            continue
        if not isinstance(value, str) or not value.strip() or not value.isprintable() or len(value) > 1024:
            raise ValueError("Each bootstrap step needs one printable line up to 1024 characters")
        if op == "install":
            if any(name not in PACKAGES for name in value.split()):
                raise ValueError("Available offline packages: " + ", ".join(PACKAGES))
        elif op == "uv":
            if index != 0 or not (PIP_INSTALL.fullmatch(value)
                                  or re.fullmatch(r"sync(?: [a-z0-9][a-z0-9_-]*)*", value)):
                raise ValueError("Start with uv pip install and locked package names")
        elif op == "native":
            if (index != 1 or steps[0][0] != "uv" or not steps[0][1].startswith("sync") or not re.fullmatch(
                    r"[a-z][a-z0-9_]{0,63}==[0-9][0-9a-z.]{0,39} v[0-9][0-9a-z.]{0,39}", value)):
                raise ValueError("Place native: module==VERSION vTAG immediately after uv: sync")
        elif op != "run":
            raise ValueError("Unknown guest bootstrap step")


def parse_step(line, number):
    match = re.fullmatch(r"  - (install|run|uv|native): +([^ ]+.*)", line.rstrip())
    if not match:
        raise ValueError(f"Line {number}: expected a bootstrap step")
    op, value = match.groups()
    if value.startswith(('"', "'")):
        # Double quoted scalars use JSON escapes. Single quotes double up in YAML.
        if value.startswith('"'):
            value = json.loads(value)
        elif re.fullmatch(r"'(?:[^']|'')*'", value):
            value = value[1:-1].replace("''", "'")
        else:
            raise ValueError(f"Line {number}: invalid quoted scalar")
    elif value[0] in "|>&*!{[#" or ": " in value or " #" in value:
        raise ValueError(f"Line {number}: quote this bootstrap value")
    return op, value


def encode(bash, steps):
    validate(bash, steps)
    return json.dumps([bash, steps], ensure_ascii=False).encode()


def decode(payload):
    request = json.loads(payload)
    if not isinstance(request, list) or len(request) != 2:
        raise ValueError("Invalid guest configuration")
    validate(*request)
    return request
