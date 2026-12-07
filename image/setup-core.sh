#!/usr/bin/env bash
# Core side of the broker link: the broker's key, its pin of the sandbox box's host key, broker.env pointed at the
# box, and the core's loopback-only sshd (the operator's way in). The sandbox is always a separate machine at 10.77.0.2
# on the private cable; nothing here runs a tool on the core itself.
# Run as root after image/provision.sh:   sudo bash image/setup-core.sh
# Idempotent: an existing key and the broker.env values you changed are kept; everything else is rewritten.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
KEY=/etc/sbx/id_ed25519
KEYSRC="$HERE/../build/keys/core"        # from image/gen-keys.sh; absent = generate the key here
KH=/etc/sbx/known_hosts
ENV_FILE=/etc/sbx/broker.env
SSHD_SNIP=/etc/ssh/sshd_config.d/10-sbx-core.conf
BOX_HOST=10.77.0.2

die() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root"
[ -x /opt/sbx/sbx-run ] || die "/opt/sbx/sbx-run missing (run image/provision.sh first)"
[ -x /usr/sbin/sshd ] || die "openssh-server not installed"
grep -q '^Include /etc/ssh/sshd_config.d/' /etc/ssh/sshd_config || die "sshd_config lacks sshd_config.d Include"

# ---- the broker's account and key (the box's authorized_keys line for this key is forced to its sbx-channel) ----
id sbxbroker >/dev/null 2>&1 || useradd --system --home /nonexistent --shell /usr/sbin/nologin sbxbroker
install -d -m 755 -o root -g root /etc/sbx
if [ ! -f "$KEY" ] && [ -f "$KEYSRC/broker_ed25519" ]; then install -m 600 "$KEYSRC/broker_ed25519" "$KEY"; fi
[ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N '' -C sbx-broker -f "$KEY"
chown sbxbroker:sbxbroker "$KEY"
chmod 600 "$KEY"
ssh-keygen -y -f "$KEY" >"$KEY.pub"
chown sbxbroker:sbxbroker "$KEY.pub"
chmod 644 "$KEY.pub"

# The group of the page/fetch gate-token files (sbx-fetch-gate). No account on the core is in it.
getent group sbx >/dev/null || groupadd -r sbx

# ---- known_hosts: the sandbox box's host key, pinned. sbx-regen-hostkeys keeps this line. ----
if [ -f "$KEYSRC/sbx_host_ed25519.pub" ]; then
  printf '%s %s\n' "$BOX_HOST" "$(cut -d' ' -f1,2 "$KEYSRC/sbx_host_ed25519.pub")" >/etc/sbx/known_hosts.box
  chmod 644 /etc/sbx/known_hosts.box
fi
[ -s /etc/sbx/known_hosts.box ] || die "no sandbox-box host key pinned: put the box's ssh_host_ed25519 key line in /etc/sbx/known_hosts.box ('$BOX_HOST ssh-ed25519 AAAA...')"
cp /etc/sbx/known_hosts.box "$KH"
chown root:sbxbroker "$KH"
chmod 640 "$KH"

# ---- broker env ----
if [ ! -f "$ENV_FILE" ]; then
  install -m 640 -o root -g root "$HERE/../harness/broker/broker.env.example" "$ENV_FILE"
fi
set_kv() { # key value: replace the line if present, else append
  if grep -q "^$1=" "$ENV_FILE"; then
    sed -i "s|^$1=.*|$1=$2|" "$ENV_FILE"
  else
    echo "$1=$2" >>"$ENV_FILE"
  fi
}
set_kv SBX_HOST "$BOX_HOST"
set_kv SBX_USER sbx
set_kv SBX_KEY "$KEY"
set_kv SBX_KNOWN_HOSTS "$KH"
# The box reboots after every job (the console can switch that off, never to a different command). The next job waits
# behind that reset, so the queue wait covers it.
set_kv SBX_RESET_CMD /usr/local/bin/sbx-reboot-and-wait
set_kv SBX_QUEUE_WAIT_S 300
chown root:root "$ENV_FILE"
chmod 640 "$ENV_FILE"
# The console reads broker.env for display; only provisioning writes it.
if getent group sbxconsole >/dev/null; then chgrp sbxconsole "$ENV_FILE"; fi

# ---- sshd: loopback only, key auth only, the operator sbxadmin (tty) and nobody else ----
# The operator reaches it from the tailnet through `tailscale serve --tcp 22 tcp://127.0.0.1:22` (SETUP.md); nothing
# else can, because sshd never listens off loopback. sbxadmin may forward to exactly two loopback ports, the bridge
# (UI/API, 9760) and the firewall console (8787); sbxremote may forward to desk-remote (8081) only; nobody else may forward anything.
cat >"$SSHD_SNIP" <<'EOF'
# managed by image/setup-core.sh
ListenAddress 127.0.0.1
AddressFamily inet
AllowUsers sbxadmin sbxremote
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
PubkeyAuthentication yes
PermitEmptyPasswords no
AllowTcpForwarding no
AllowAgentForwarding no
X11Forwarding no
PermitTunnel no
GatewayPorts no
PermitTTY no
PermitUserEnvironment no
Match User sbxadmin
    PermitTTY yes
    AllowTcpForwarding local
    PermitOpen 127.0.0.1:9760 127.0.0.1:8787
# sbxremote: tunnel to desk-remote (8081) and nothing else; no tty, no command (docs/REMOTE.md).
Match User sbxremote
    AllowTcpForwarding local
    PermitOpen 127.0.0.1:8081 127.0.0.1:8082
    ForceCommand /usr/sbin/nologin
EOF
chmod 644 "$SSHD_SNIP"
rm -f /etc/ssh/sshd_config.d/10-sbx-lite.conf          # an install from before lite mode was removed
sshd -t || die "sshd config invalid (see $SSHD_SNIP)"

# ---- services ----
systemctl daemon-reload
systemctl disable --now ssh.socket >/dev/null 2>&1 || true   # socket activation would bypass ListenAddress
systemctl enable ssh
systemctl restart ssh
systemctl enable sbx-broker
systemctl restart sbx-broker

echo "Core set up. sshd on 127.0.0.1 only (sbxadmin); broker -> sbx@$BOX_HOST via the forced channel."
