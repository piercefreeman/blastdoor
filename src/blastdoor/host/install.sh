#!/bin/bash
# Run from the reviewed root-owned staging directory. No project input here.
set -euo pipefail
umask 077
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
die() { echo "$*" >&2; exit 1; }
[[ $EUID == 0 && $(stat -c '%u:%a' .) == 0:700 ]] || die "Use a private root-owned staging directory"
[[ -c /dev/kvm && -d /run/systemd/system && -f /sys/fs/cgroup/cgroup.controllers ]] || die "Need KVM, systemd and cgroup v2"
findmnt -rn -M /run -t tmpfs >/dev/null || die "/run must be tmpfs"
for f in install.sh blastdoor.service SHA256SUMS config.json initramfs.cpio.gz /usr/local/bin/{jailer,firecracker} /var/lib/firecracker/example/vmlinux; do
    [[ ! -L $f && -f $f && $(stat -c %u "$f") == 0 && $(stat -c %a "$f") =~ ^[0-7][0145][0145]$ ]] || die "Unsafe input $f"
done
client=${1:?provide the local account name}
[[ $client =~ ^[a-z_][a-z0-9_-]*$ && $(id -u "$client") -ge 1000 && $(id -gn "$client") == "$client" ]] || die "Need a regular account with private primary group"
cgid=$(id -g "$client")
[[ $(getent group "$cgid" | cut -d: -f4) == "" && $(getent passwd | awk -F: -v g="$cgid" '$4==g{print $1}') == "$client" ]] || die "Client group must be private"
install -m 0600 /var/lib/firecracker/example/vmlinux .
sha256sum --strict --check SHA256SUMS
dest=/var/lib/blastdoor
account=fc-blastdoor
unit=/etc/systemd/system/blastdoor.service
policy=/etc/polkit-1/rules.d/55-blastdoor.rules
if systemctl is-active --quiet blastdoor.service; then die "Stop the existing session first"; fi
if [[ -f $dest/.managed ]]; then
    [[ ! -L $dest && $(cat "$dest/.managed") == "$client" ]] || die "Existing slot has a different owner"
else
    [[ ! -e $dest && ! -e $unit && ! -e $policy ]] || die "Destination already in use"
    if getent passwd "$account" || getent group "$account"; then die "Account already in use"; fi
    # Catch unit syntax errors before making any persistent account changes.
    mkdir -p rendered
    sed -e "s/@UID@/999/g;s/@GID@/999/g;s/@CLIENT_GID@/$cgid/g" blastdoor.service > rendered/blastdoor.service
    systemd-analyze verify ./rendered/blastdoor.service
    useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$account"
fi
uid=$(id -u "$account")
gid=$(id -g "$account")
[[ $uid -gt 0 && $gid -gt 0 && $(id -gn "$account") == "$account" && $(id -G "$account") == "$gid" ]] || die "Expected isolated VMM account"
mkdir -p rendered
sed -e "s/@UID@/$uid/g;s/@GID@/$gid/g;s/@CLIENT_GID@/$cgid/g" blastdoor.service > rendered/blastdoor.service
systemd-analyze verify ./rendered/blastdoor.service
install -d -o root -g "$account" -m 0750 "$dest"
echo "$client" > "$dest/.managed"
install -o root -g "$account" -m 0440 config.json vmlinux initramfs.cpio.gz SHA256SUMS "$dest/"
(cd "$dest" && sha256sum --strict --check SHA256SUMS)
install -o root -g root -m 0644 rendered/blastdoor.service "$unit"
systemctl daemon-reload
cat > rendered/55-blastdoor.rules <<RULE
polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.systemd1.manage-units" &&
        action.lookup("unit") == "blastdoor.service" && subject.user == "$client" &&
        (action.lookup("verb") == "start" || action.lookup("verb") == "stop"))
        return polkit.Result.YES;
});
RULE
install -o root -g root -m 0644 rendered/55-blastdoor.rules "$policy"
echo "Blastdoor installed for $client. No VM started."
