#!/bin/sh
# First boot only (see sbx-ssh-hostkeys.service): generate this copy's SSH host keys, then rewrite the broker's
# known_hosts from the sandbox box's pin. The core's own key is never pinned: the broker talks only to the box, and a
# loopback pin (lite mode, removed 2026-11-28) would let a misconfigured broker run jobs on the core itself.
set -eu
ssh-keygen -A
: > /etc/sbx/known_hosts
[ -s /etc/sbx/known_hosts.box ] && cat /etc/sbx/known_hosts.box >> /etc/sbx/known_hosts
chown root:sbxbroker /etc/sbx/known_hosts
chmod 640 /etc/sbx/known_hosts
