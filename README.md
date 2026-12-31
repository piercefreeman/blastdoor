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
files including Python 3.14. The CLI binary is for this local install. Keep
the kit private. Do not redistribute it. To build as the regular user,
run `blastdoor setup --claude` in a trusted environment.
The builder prints a digest of the five-file manifest in the order shown
below. Verify the reference digest independently before invoking the installer.
Review the unit and installer from the root-owned stage. Use the actual path
to your kit. Keep administrator commands out of project-controlled files.

```bash
# In an existing root shell, replace EXPECTED_DIGEST with your reviewed digest
(
  set -euo pipefail
  kit=/absolute/path/to/claude-kit
  account=YOUR_LOGIN
  cd "$(mktemp -d /root/blastdoor-claude.XXXXXXXX)"
  files=(install.sh blastdoor-claude.service config.json initramfs.cpio.gz SHA256SUMS)
  for f in "${files[@]}"; do
    install -m 0600 "$kit/$f" .
  done
  hash=$(sha256sum "${files[@]}" | sha256sum | cut -d' ' -f1)
  [[ "$hash" == EXPECTED_DIGEST ]] || { echo 'Digest mismatch'; exit 1; }
  bash install.sh "$account"
)
```

The installer creates fc-blastdoor-claude, /var/lib/blastdoor-claude and a
start/stop grant for blastdoor-claude.service. No service starts at install.
Run the following from the regular user terminal. Test verifies the snapshot,
read-only mount, PTY availability and CLI version with no login or relay.

```bash
blastdoor doctor --claude
blastdoor test native.yml && blastdoor run native.yml
```

Use `/model` to choose a model or Shift+Tab to cycle available permission modes.
Built-in slash commands are enabled. Project `.claude` directories stay excluded.
Disconnect with Ctrl-]. In another terminal run `blastdoor status --claude --watch`
or `blastdoor stop --claude`. The two modes share one CLI session lock.
The clock limit is enforced by the client with a separate 60-minute service cap.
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
Claude Code is launched in [restricted mode](https://code.claude.com/docs/en/cli-reference)
with Read, Glob and Grep, no project MCP servers and no command tools. It can
send scoped file contents to Anthropic without a manual attachment. Review the
scope and sharing permissions first. The user terminal and host controller are
trusted. The guest and controller are not a general-purpose interactive SSH shell.

## Default reader mode

Use a regular terminal on the Ubuntu KVM host as the local login user. The package
has no third-party Python runtime dependencies. With Python 3.12+ and uv 0.14, run
these commands after creating `reader.yml` as shown under Reader profiles.

```sh
blastdoor plan reader.yml
blastdoor setup --install
blastdoor test reader.yml
blastdoor run reader.yml
```

If ~/.local/bin is outside PATH, use `uv run --offline blastdoor` in this directory.
`--offline` affects uv package resolution. Online chat still contacts Anthropic.
The CLI prompts for a hidden API key unless ANTHROPIC_API_KEY is already set.
Use a dedicated workspace key with an independent spend cap and access to the
[configured model](https://platform.claude.com/docs/en/models/mythos-5-2/overview).
Blastdoor uses the [Messages API](https://platform.claude.com/docs/en/api/migration-2026-10-21).
There is no automatic model fallback or Claude Code login reuse.

**Review the package before installing the service.** Only `setup --install`
uses sudo. It builds a static guest, stages administrator-owned copies, checks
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

Only name and source are required. Blastdoor accepts a restricted flat YAML subset
with unquoted, space-free scalars and comments. Duplicate keys, unknown settings,
anchors, sequences, tags, shell expressions and interpolation are rejected.
Choose a trusted local Git checkout. Relative paths resolve beside the YAML.
Scope defaults to the whole commit (.) and may select one directory or file.
The default limits are 30 minutes, 20 attempts and 4096 output tokens per
response. Maximums are 60 minutes, 100 attempts and 16384 tokens. Attempts
include errors. Token counters use API response usage. They are not a dollar cap.
The guest configuration is fixed. YAML cannot add network, shares, credentials
or executable hooks.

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
- In another terminal, use `blastdoor status --watch` for systemd state, CPU time,
  memory, tasks and recent session counters. Counters refresh between prompts.
  `blastdoor stop` stops the slot. It cannot cancel an already submitted API call.
- One login account and one live VM per host. /exit, EOF, interrupts and
  connection failures trigger cleanup. A hard systemd lifetime limit also applies.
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
protocol. They use a fixture Git repository and mock the API. They do not prove
a live Firecracker boot, host isolation or account access.
