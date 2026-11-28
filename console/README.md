# sbx-console (Enclave console)

Local control panel for Enclave's sandbox gateway: **Firewall** (nftables gateway for the sandbox's traffic),
**Tools** (health of what's in `tools.list`, enable/disable, timeouts; the network flag is shown, and set only by editing `tools.list`) and **Settings** (read-only broker env, mode, reset switch).
Stdlib Python, one static page, no framework. Binds `127.0.0.1:8787`; every API call needs the bearer token.

Tools are deliberately **not** installable from the UI. Adding one means writing sandbox code and a contract in
DeskboxTools (the `tools/` submodule); `sync.py` generates the desk stub and validates the pair, then re-pin in agent-desk.
The Tools tab shows the stub hash to pin.

## The strongest setup

A VM limits the damage a misbehaving agent or tool can do. It does not make it safe: a VM escape lands on the host.
The strongest setup puts the **sandbox on its own device that knows only the core's address**. The core is that
device's gateway and decides what its traffic may reach. Keep the firewall in default-deny.

Rules live in two profiles (`session`, `build`), each with an allow list and a block list (blocks win). Rule edits and profile switches apply
instantly and are saved at once; only management-access changes keep the 60 s confirm. A build profile can carry a timer after which the console
switches back to session.

Status: implemented and verified. The allowlist applies to the forward chain for the sandbox interface (`sbx_ifaces`, default `eth1`),
DNS from the sandbox is redirected to the first resolver you list, sandbox traffic is masqueraded, and the core's own output is open.
`console/test_netns.sh` proves the rules on a real kernel in throwaway namespaces; `image/smoke-test*.sh` prove them on the two machines.

## Modes (the console reports `full` or `local`)

- **full:** `SBX_HOST` points at the separate sandbox box (10.77.0.2). The broker key is forced through `sbx-channel`, which runs
  `sbx-run`, `reset` and `install`; `sbx-push-tools` sends `tools.list`, `toollist.py`, `sbx-run` and the tools, including
  the page/fetch gate token.
- **local:** `SBX_HOST` empty or loopback. Unsupported: the console shows a warning.

## Install (Debian 13)

```sh
sudo apt install nftables python3 bubblewrap openssh-server
sudo useradd --system --home /nonexistent --shell /usr/sbin/nologin sbxconsole
sudo install -d -o sbxconsole -g sbxconsole /etc/sbxfw
sudo install -d /opt/sbx-console/common
sudo install -m 644 console/sbx_console.py console/ui.html /opt/sbx-console/
sudo install -m 644 common/toollist.py /opt/sbx-console/common/
sudo install -m 644 console/nftables.conf /etc/nftables.conf      # Debian's stock path
sudo install -m 644 console/sbx-console.service /etc/systemd/system/
sudo -u sbxconsole SBXC_ETC=/etc/sbxfw python3 /opt/sbx-console/sbx_console.py --init   # token + default-deny ruleset
sudo chgrp sbxconsole /etc/sbx/tools.list /etc/sbx/broker.env
sudo chmod 0664 /etc/sbx/tools.list      # the Tools tab writes it
sudo chmod 0640 /etc/sbx/broker.env      # the Settings tab only reads it; `image/setup-core.sh` owns the file
sudo systemctl enable --now nftables sbx-console
sudo cat /etc/sbxfw/token      # paste into the page at http://127.0.0.1:8787
```

Fresh install = **no egress at all**. Add what the agent needs, e.g. `openrouter.ai 443` and a DNS resolver, then
Apply. A change goes live immediately and **reverts after 60 s unless you confirm**, so a bad rule can't lock you out.
Only confirmed rules are saved to `/etc/sbxfw/ruleset.nft`, which `nftables.service` loads at boot.

## Known limits

- Hostnames are resolved when you apply. CDN hosts rotate IPs; re-apply if a service stops working.
- The revert timer lives in the console process. If it crashes mid-window, the unconfirmed rules stay until reboot.
- If the core has no `systemd-journal` access the blocked-attempts list is empty (the unit adds the group).
- The shipped reset hook is `sbx-reboot-and-wait` (about 65 s, 63 s of it the box rebooting).

## Tests

`python3 console/test_console.py` (no root). Real-nft behaviour (apply, revert, confirm, cancel, boot-file check) was
verified in a throwaway network namespace under WSL2 Debian.
