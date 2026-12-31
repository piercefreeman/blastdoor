# Blastdoor

Blastdoor runs a read-only Git snapshot in a disposable Firecracker microVM.
Choose **reader** mode to share individual files through a host-side chat client,
or **Claude Code** mode to run the official CLI in the guest. Both modes keep the
checkout off the guest filesystem until startup and pass its contents over vsock.

This is an experimental Linux project for a specific Firecracker host configuration.
Review the host requirements and trust boundaries below before installation.
The repository contains source and tests only. Build guest images locally.
Keep YAML profiles, credentials, downloaded binaries and generated kits private.

## Install the CLI

From a trusted checkout with Python 3.12+ and uv 0.14, run `uv tool install .`.
Create a local YAML file using one of the examples below. They assume the repository
you want to inspect is in a sibling directory named `example-project`.
The two service kits are installed independently.

Blastdoor uses color in interactive terminals. Set \`NO_COLOR=1\` to disable it.
Redirected output and \`TERM=dumb\` stay plain. Run \`blastdoor --help\` for
commands or \`blastdoor run --help\` for the options on an individual command.

## Install and update the host service

`blastdoor bootstrap` installs Claude Code by default. Select `--reader`
for the reader or `--slot 2` for a second service. This command updates the
host service. The YAML `bootstrap` script runs later, inside individual VMs.

**First install with separate login and root shells**

1. As the regular user, install the reviewed package with uv. The installer
   expects `~/.local/bin/blastdoor`. Run `blastdoor bootstrap` to generate
   `~/.local/share/blastdoor/admin.py` and print its one-time installation line.
2. Review the helper and its digest, then run that line in a root Bash shell.
   It copies and verifies the file before installing the root command at
   `/usr/local/sbin/blastdoor`. It grants no additional sudo or polkit rights.
3. End any session using the target service. Run the following in that root
   shell for the initial installation and subsequent guest updates.

```sh
blastdoor bootstrap
```

The command builds from the regular user's currently installed Blastdoor
package. To pick up new source changes, first run `uv tool install --force .`
as that user in a trusted, updated checkout. Bootstrap does not fetch GitHub
releases. Changes to the administrator helper, kernel pin, approved host
templates or login account require repeating the one-time verification.
The root command refuses to update an active service and leaves the VM stopped.

**With existing sudo access**, run `blastdoor bootstrap --sudo` as the
regular user to install or refresh the helper and service in one command.
Review the package before using this option. To check a build without
root access or persistent changes, run `blastdoor bootstrap --check`.

**Trust boundary.** The standalone root helper uses isolated system Python.
It starts the builder under the selected login UID and primary GID with an
empty supplementary group list and a minimal environment. The builder
supplies an opaque guest image and the expected kit digest through a pipe.
The administrator trusts this user to supply guest code. The digest checks
transfer integrity and agreement with the approved templates. It does not
authenticate the guest's provenance. Only the root-owned helper supplies the
host installer, unit, configuration and kernel pin. The helper reconstructs
and checks the five-file kit in a private staging directory and removes the
directory after the installation attempt. No profile or login is needed.
The underlying installer creates an exact-unit start/stop grant for each slot.

## Run, detach and resume

Background sessions require tmux at `/usr/bin/tmux` on the host. Each uses
a private tmux server in the login user's runtime directory and a dedicated
controller terminal. No tmux configuration or plugins from your home directory
are loaded. No guest image change is needed for this feature.

The YAML `name` is your session ID. For a profile named `example-project`,
run the following commands after installing the corresponding service.

```sh
blastdoor run native.yml
blastdoor ls
blastdoor attach example-project
```

`run` returns once the controller has initialized the VM and prints an attach
command. During startup, `run`, `run --foreground` and `test` stream dependency
progress to the invoking terminal. Each wheel appears as its download or cache
check finishes. The launcher then reports transfer, offline installation
and bootstrap completion. Background sessions use a private pipe for these
events. Bash output and session text stay out of the progress stream.

Guests built with 0.9.0 or later also report the intermediate uv stages.
Older guests with wheel support still report the start and final result.
To update a stopped guest, run `blastdoor bootstrap` in the root shell.

If you use reader mode without an API key in the environment, the
hidden key prompt is waiting when you attach. Model authentication can still
fail after startup. A session consumes resources and session time even when
detached.

- **Scroll and select** with your terminal’s normal gestures. Guests built
  with 0.10.1 or later run Claude Code inline. In Rex or Ghostty on macOS,
  scroll with the trackpad, drag to select, press ⌘C to copy and ⌘V to paste.
  Ctrl+C still interrupts a command in a shell.
- **Older fullscreen guests** keep the conversation inside Claude. Reattach
  with the current CLI to route the wheel to Claude. In Rex, sessions started
  before Blastdoor tracked fullscreen mode may scroll in half-page steps.
  In this mode, dragging selects in tmux and copies on release if your terminal
  allows clipboard writes. For native selection, update the stopped guest with
  `blastdoor bootstrap` as root before your next run.
- **Detach** with Ctrl+B followed by lowercase d. The terminal, scrollback and
  chat stay alive. If already inside tmux with its default prefix, press Ctrl+B
  twice before d to send the prefix through the outer session.
- **Resume** with `blastdoor attach` when there is one background session.
  With multiple sessions use the ID shown by `blastdoor ls`. The runtime
  (`reader` or `claude-code`) is listed separately. Each attach replays up to
  1,000 rows of earlier output into local scrollback as plain text. That
  output can remain in your terminal after detaching or stopping the VM.
- **Copy with the keyboard in tmux** by pressing Ctrl+B then [,
  move with the arrows, press Space to begin a selection and Enter to copy.
  Ctrl+B then ] pastes the tmux buffer. Terminals supporting OSC 52 can
  receive the selection on the system clipboard. Guest clipboard sequences
  remain blocked.
- **Monitor** with `blastdoor status example-project --watch`.
- **Stop** with `blastdoor stop example-project`.
- **Foreground** sessions use `blastdoor run native.yml --foreground` (or
  `-f`). They use the original service for that runtime and cannot be reattached.
- **Local reader** mode uses `blastdoor run reader.yml --local`, then
  `blastdoor attach example-project` for the reader profile below.

Names must be unique across running background sessions, even across runtimes.
Give the two example profiles different names if you plan to run them together.
Existing tmux sessions keep working. The old shortcuts `reader` and `claude`
work when no name matches and exactly one session uses that runtime.

Processes under the same login account can access a detached terminal. Treat
it as sensitive. Detaching doesn't extend the time limit, and reboot or login
session cleanup can terminate the controller.

## Open a shell and take fixes out

For Claude Code profiles with `bash: true`, the 0.10.0 guest creates a
writable copy of the selected snapshot at `/work` after bootstrap. Claude
and your shells start there and share files, dependencies, the Claude login
and the existing API relay. The original at `/workspace` stays read-only.
The copy lives on a separate 160 MiB RAM filesystem with `noexec` set.
The host checkout is never mounted. Reader sessions do not provide a shell.

Update the stopped guest once with `blastdoor bootstrap` as root, then
start a fresh session. From another host terminal, run the following.

```sh
blastdoor attach example-project --bash
```

This opens a fresh unprivileged Bash prompt, even while Claude is attached.
Run commands such as `python -m pytest`. Use `exit`, Ctrl+D or Ctrl+]
to close just this shell. Files persist for the life of the VM. Shell
variables and the current directory are local to each shell.

**Export before stopping the VM.** Pause editing while exporting. Run these
commands on the host from the project checkout.

```sh
blastdoor diff example-project
blastdoor export example-project > ../fixes.patch
git apply --stat ../fixes.patch
git apply --check ../fixes.patch
```

Review the saved patch, including new files, for unintended edits and secrets.
After review, `git apply ../fixes.patch` applies it to the checkout. The check
only tests applicability. Blastdoor never applies a patch automatically.

The host requests the changes over a separate vsock connection and checks
original bytes against the upload hashes. It builds a unified diff for UTF-8
text additions, edits and deletions within the selected scope. Links, binary
changes, excluded paths and special files are rejected. Mode-only changes
are ignored. New untracked Python cache directories and the managed native
extension link are omitted. Limits are 128 changes, 2 MiB and 100,000 newlines per file version,
8 MiB of combined inputs and 8 MiB of patch output. Treat the result as
untrusted. A compromised guest could omit changes or include unrelated
content in an otherwise valid edit.

## Run multiple sessions of the same runtime

Each installed service (slot) runs one VM at a time. The original services
provide one reader and one Claude Code slot. Background launches automatically
choose a free installed slot for the requested runtime. Each slot has its own
VMM account, systemd unit, start/stop grant, socket, locks and memory limit.
Budget for the combined memory and CPU usage of all active slots.

To add capacity, provision another service once. Slot numbers range from 1
(the original service) to 99. From the root shell run
`blastdoor bootstrap --slot 2` for a second Claude Code service or
`blastdoor bootstrap --reader --slot 2` for a second reader.

Check an additional Claude Code service without logging in or starting a relay.

```sh
blastdoor doctor --claude --slot 2
blastdoor test native.yml --slot 2
```

Use the same `run`, `attach`, `status` and `stop` commands with each session's
ID. For service diagnostics or recovery without a controller, use
`blastdoor status --claude --slot 2` or `blastdoor stop --claude --slot 2`.
Omitting `--slot` in service commands selects slot 1. Omitting `--claude`
selects the reader. Service selection stays out of YAML.

## Session lifetime

Both runtimes use the profile's `minutes` value. Set a positive whole number,
such as `minutes: 240` for four hours. The default is 30 minutes. The countdown
starts after snapshot upload and continues while detached. Changing a profile
only affects new sessions.

The controller stops its service when time expires. Neither service template
sets a separate wall-clock deadline. CPU, memory, task and shutdown limits
still apply. A hung controller could keep a VM alive. Use `blastdoor stop SESSION_ID`
to stop a background session manually.

On hosts with the original one-hour systemd limit, apply a persistent override
as root for each already installed unit. No guest rebuild is required.

```sh
for unit in blastdoor.service blastdoor-claude.service; do
  [ -f "/etc/systemd/system/$unit" ] || continue
  printf '[Service]\nRuntimeMaxSec=infinity\n' |
    systemctl edit --stdin --drop-in=90-blastdoor-runtime.conf "$unit"
  systemctl show "$unit" -p RuntimeMaxUSec
done
```

## Native Claude Code mode

Save this profile as `native.yml` and choose a model your account can access.

```yaml
name: example-project
source: ../example-project
scope: .
runtime: claude-code
model: claude-mythos-5-2
minutes: 30
```

### Bootstrap and Bash

Write a Bash script directly in the Claude Code profile. Both settings are
optional. The script runs before the session, even if Bash access for Claude
is disabled.

```yaml
bash: true
bootstrap: |
  uv pip install pytest httpx
  python -c 'import pytest, httpx'
  scratch=/tmp/checks
  mkdir -p "$scratch"
  cd "$scratch"
  python --version > python-version.txt
```

The first line in this example uses locked packages as described below.
Skip that line when you only need the bundled tools. The image provides
`uv`, `python` and `python3` (the same interpreter), Bash, rg and common
BusyBox commands. Script profiles also enable offline pip, curl and jq.

The default model tools are Read, Glob and Grep. `bash: true` explicitly
adds Bash in [restricted mode](https://code.claude.com/docs/en/cli-reference)
with [manual permissions](https://code.claude.com/docs/en/permission-modes).
Claude Code may run some commands without a prompt. You can also use `!`
yourself in the Claude terminal. Commands execute as the guest user. They can
read the copied Claude login, run repository code, write to disposable storage
and use the same relay as Claude. Review projects and commands accordingly.

Use a literal block (`|` or `|-`) and indent the whole script. The profile
limit is 8 KiB. After any initial offline install, the script runs in one
unprivileged Bash process with `-euo pipefail` and a 30-second budget.
The starting directory is the read-only snapshot at `/workspace`. Variables
and directory changes carry across lines within that shell. Claude starts
in `/work` for Bash-enabled sessions and `/workspace` otherwise, with a fresh
environment. Files in `/tmp` and `$HOME` survive
for the session. Both writable directories have `noexec` set. To install
a reviewed pure Python wheel from the snapshot, use a command such as
`python -m pip install --no-deps ./wheels/example_pkg-1.0-py3-none-any.whl`.

`blastdoor plan` summarizes the script without executing it. Both `test` and
`run` execute it inside the VM before the relay opens or the host reads the
Claude login. On failure the VM shuts down and the controller reports the
step number without forwarding command output. Use trusted scripts and
packages, since their changes can affect the later authenticated session.
There is no Docker daemon, apt repository or general internet access inside
the VM. Existing profiles with a list of typed steps remain supported.

After upgrading from an older guest, run `blastdoor bootstrap` once in the
root shell for each Claude Code service. Script edits take effect on the
next launch without rebuilding the image.

Inside Claude, run `! blastdoor-check` to check tools, a read-only workspace,
loopback-only interfaces and an HTTP 403 from the local proxy for a reserved
test destination. This check does not contact external sites or prove isolation
against every possible route.

### Locked Python dependencies

To install locked dependencies offline, start the block with a standalone
`uv pip install` command. Give literal package names or exact `name==version`
pins. The following script installs three packages and their dependencies.

```yaml
bootstrap: |
  uv pip install pytest pytest-asyncio httpx
  python -c 'import pytest, pytest_asyncio, httpx'
```

Blastdoor recognizes just that first command, skipping blanks and comments.
It stages the matching wheels and runs the install with fixed offline flags
inside the VM. Put the package names on one line or use a backslash to
continue the line. Later commands and commands with flags, shell expansions
or other shell syntax go directly to Bash with no package fetching.

`blastdoor plan` selects compatible wheels from the committed root `uv.lock`
without downloading packages. This requires Ubuntu system Python 3.14 with
`python3-packaging`. The guest image builder uses `/usr/local/bin/uv`.
The first `test` or `run` for this profile needs **host** access to
`files.pythonhosted.org`. The host verifies wheel sizes and SHA-256 hashes
against the lockfile and caches them under `~/.cache/blastdoor/wheels`.
The registry can see the requested package artifacts. Use only reviewed
lockfiles. Source distributions, local dependencies, private indexes and
lockfiles with multiple versions of the same package are unsupported.

Blastdoor sends wheels over vsock and checks the received hashes. The guest
uses `uv pip install` offline with no builds or dependency resolution. It
installs as an unprivileged user into a separate 512 MiB tmpfs, then seals
that mount read-only before enabling native extension loading. The limits are
128 wheels, 64 MiB each and 192 MiB total compressed. The guest has 384 MiB
of scratch space in `/tmp`. Use `python -m pytest` in this environment.
No compiler or package registry is needed in the guest.

For a mixed Python/Rust project, include the editable project's exact pin
in the initial install, e.g. `uv pip install example==1.2.3 pytest`. The host
compares the committed `src`, `crates`, `Cargo.toml` and `Cargo.lock` trees with
the local `v1.2.3` tag before selecting its published native wheel. A release
like `1.2.0.dev3` can also use a shortened tag such as `v1.2.dev3`. The
release metadata and wheel hash come from `pypi.org` on first use.
This trusts the published binary and does not prove its build provenance.
The guest keeps the matching extension in the package directory and
links its Python sources and resources from the read-only snapshot.
This mode requires a matching Linux wheel and a same-named package
directory and extension. It does not run a project build on the host.

### Login and installation

The native runtime uses the regular login user's [Claude Code login
file](https://code.claude.com/docs/en/authentication) from the fixed path
`~/.claude/.credentials.json`. No access to /root or other login profiles.
Use `claude auth status --text` as that user to check the host session.
Only `run` loads the login, after the guest and snapshot checks. Keep the file
private (0600, regular file, no links). The guest receives one copy in a private
tmpfs home, with no persistent volume or write-back. No other Claude settings
or host home directories are shared. Refresh or revocation may affect your
original session. A copied login may still require interactive onboarding or
reauthentication. A compromised guest could use or disclose your session.
A subscription does not by itself grant Mythos access.

**Build and installation.** The native guest builder uses the local Linux
Claude Code 2.1.358 executable pinned by hash and Ubuntu 26.04 system runtime
files including Python 3.14, the system pip wheel (python3-pip-whl), BusyBox,
curl and jq. Keep the kit private. Use the [host installation steps](#install-and-update-the-host-service)
above. For a build-only copy to review, run `blastdoor setup --claude` as
the regular user. The builder prints the five-file kit digest.

The installer creates fc-blastdoor-claude, /var/lib/blastdoor-claude and a
start/stop grant for blastdoor-claude.service. No service starts at install.
Run the following from the regular user terminal. Test verifies the snapshot,
read-only mount, PTY availability, CLI version, requested bootstrap and tool checks with no login or relay.

```bash
blastdoor doctor --claude
blastdoor test native.yml && blastdoor run native.yml
```

Use `/model` to choose a model or Shift+Tab to cycle available permission modes.
Built-in slash commands are enabled. Project `.claude` directories stay excluded.
Ctrl-] in Claude's terminal ends the VM session. To monitor the example session, run
`blastdoor status example-project --watch`.
Token and request limits from the reader are unavailable in native mode.

**Boundary.** The native service gives the guest 2 vCPUs and 4 GiB RAM. It has
no disk or NIC. It has loopback and an explicit network path through vsock.
The host only relays TLS for public addresses resolved from api.anthropic.com
and platform.claude.com on port 443, using the ClientHello server name.
These are the [Claude API and OAuth endpoints](https://code.claude.com/docs/en/network-config).
The relay cannot police encrypted requests or guarantee confidentiality against
a compromised guest. Separate SSO, updater and plugin endpoints are blocked.
The credential remains usable inside the guest. The host does not forward
environment tokens, tool outputs or credentials into the reader API client.
Claude Code starts in restricted mode with project MCP servers disabled.
Shell access for the model requires `bash: true`. It can
send scoped file contents to Anthropic without a manual attachment. Review the
scope and sharing permissions first. The user terminal and host controller are
trusted. The guest and controller are not a general-purpose interactive SSH shell.

## Default reader mode

The package has no third-party Python runtime dependencies. On the KVM host, run
`blastdoor bootstrap --reader` from the configured root shell. After creating
`reader.yml` as shown under Reader profiles, run these as your regular user.

```sh
blastdoor plan reader.yml
blastdoor test reader.yml
blastdoor run reader.yml
```

If ~/.local/bin is outside PATH, use `uv run --offline blastdoor` in this directory.
`--offline` affects uv package resolution. Online chat still contacts Anthropic.
The reader terminal prompts for a hidden API key unless ANTHROPIC_API_KEY is already set.
Use a dedicated workspace key with an independent spend cap and access to the
[configured model](https://platform.claude.com/docs/en/models/mythos-5-2/overview).
Blastdoor uses the [Messages API](https://platform.claude.com/docs/en/api/migration-2026-10-21).
There is no automatic model fallback or Claude Code login reuse.

**Review the package before installing the service.** The original reader
command `blastdoor setup --install` is also available to sudo users. It builds a static guest, stages administrator-owned copies, checks
hashes and runs the supplied host installer. It creates one dedicated fc-blastdoor
account, /var/lib/blastdoor, a blastdoor.service unit and a polkit rule allowing the
installing login user to start and stop only this unit. It leaves the VM stopped.
It never reads a profile or repository as root. Run `blastdoor setup --out ./kit`
for a build-only preview. The service runs the fixed guest regardless of profile.
Review changes before re-running installation after an upgrade.

This first host adapter targets x86-64 Ubuntu, systemd 259, cgroup v2, tmpfs /run,
polkit, a private login group, Git, GCC with static glibc, GNU cpio, KVM, the
existing /usr/local/bin/{firecracker,jailer} 1.19 installation and the
hash-pinned kernel at /var/lib/firecracker/example/vmlinux. A different host
needs a reviewed kernel with built-in PCI, virtio-vsock, seccomp and initramfs
support. Review kernel and VMM patches, root ownership and the
[production host guidance](https://github.com/firecracker-microvm/firecracker/blob/main/docs/prod-host-setup.md).
A pin alone does not establish provenance.

## Reader profiles

Save this profile as `reader.yml`. Change `scope` to a tracked file, a directory, or `.` for the full commit.

```yaml
name: example-project
source: ../example-project
scope: src
minutes: 20
model: claude-mythos-5-2
max_requests: 12
max_tokens: 4096
```

Only name and source are required. Reader profiles accept a restricted flat YAML subset
with unquoted, space-free scalars and comments. Duplicate keys, unknown settings,
anchors, sequences, tags, shell expressions and interpolation are rejected.
Only Claude Code profiles accept `bash` and `bootstrap`.
Choose a trusted local Git checkout. Relative paths resolve beside the YAML.
Scope defaults to the whole commit (.) and may select one directory or file.
The default limits are 30 minutes, 20 attempts and 4096 output tokens per
response. The reader allows up to 100 attempts and 16384 tokens per response. Attempts
include errors. Token counters use API response usage. They are not a dollar cap.
The reader guest configuration is fixed. YAML cannot add network, shares,
credentials or executable hooks to the reader.

`blastdoor plan reader.yml --files` shows eligible paths. Blastdoor reads regular
blobs from local HEAD, skipping symlinks, submodules and common secret filenames.
It excludes the working tree, local edits and untracked files. Filters cannot
detect embedded secrets. Limit scope to at most 10,000 files and 64 MiB.
A profile is trusted local input. Review its source and scope before use.

## Reader chat and monitoring

```text
/files README
/show README.md
/attach README.md
What does this project do? Which parts of the README support your answer?
/status
/clear
/exit
```

- /files searches the local manifest. Use a number or exact path for /show
  and /attach. /show reads from guest memory and verifies the returned bytes.
- /attach stages UTF-8 text for the **next** message. /pending lists it.
  Each send allows 16 files and 128 KiB total attachments. The request body
  including history is capped at 512 KiB.
- Chat sends your message together with staged paths, their contents and prior
  chat history to Anthropic. No automatic source uploads to the model. /clear
  discards local history and attachments but cannot recall previous transmissions.
  The terminal may retain scrollback. No chat transcript is saved by Blastdoor.
- The model receives no tools. Its output is displayed as text, with terminal
  controls escaped. It cannot execute commands or request arbitrary files.
- `blastdoor run reader.yml --local` opens a local browser without API calls.
  `blastdoor test reader.yml` checks every file through the real VM, then stops.
- In another terminal, use `blastdoor status example-project --watch` for systemd state, CPU time,
  memory, tasks and recent session counters. Counters refresh between prompts.
  `blastdoor stop example-project` stops that session. It cannot cancel an already submitted API call.
- /exit, EOF, interrupts and
  connection failures trigger cleanup.
  Check `blastdoor doctor` and `sudo journalctl -u blastdoor.service -n 40 --no-pager`
  for failures. Do not run an unjailed fallback.

## Reader trust boundary

The guest has no drives, NIC, host file mount, API key, Firecracker control API,
shell or executable project code. The jailer runs the VMM under a separate UID
with a private network, device restrictions, default VMM seccomp, 512 MiB
guest RAM, a 768 MiB service limit, no service swap and one CPU. A single
[vsock](https://github.com/firecracker-microvm/firecracker/blob/main/docs/vsock.md)
connection is initiated from the host. The CLI checks the Unix peer UID.
The guest accepts the host CID, drops privileges and uses seccomp before
ingesting data. It has one read-only index protocol, no file paths, and no
command or proxy operation. The guest kernel and initramfs are fixed admin inputs.
The manifest stays with the controller. Every returned blob must match the
original length and SHA-256. This check does not attest the guest.

The Python controller is trusted and runs as your login user. It has normal
user permissions. The fixed HTTPS endpoint and refusal of redirects are client
policy, not a kernel egress firewall. Use a dedicated login and external egress
controls if required. The VM swap policy does not cover the controller or
host crash dumps. The model runs remotely. Confirm data-sharing authorization
before sending source.

## Development

```sh
uv run --offline python -m unittest discover -s tests -v
uv build --offline
```

Tests compile the guest reader with pipe transport and exercise its seccomp and
protocol. They use a fixture Git repository and mock the API. A tmux test attaches and detaches twice when local Unix sockets are available. Tests do not prove a live Firecracker boot, host isolation or account access.
