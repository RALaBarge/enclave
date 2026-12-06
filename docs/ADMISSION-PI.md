# Admission note: Pi 1.2.0

Evidence for `HARNESS-ADMISSION.md` §2 items 1 and 2, taken 2026-12-06 from the running core (`ai`), as `sbxadmin`. Pi 1.2.0
(`/usr/local/bin/pi` sha256 `80a14fd5…cf91`), desk extension `/opt/pi-bridge/desk-extension.js` sha256 `c44667ba…a06c`, model
`deepseek-flash`. Booted-image hash not recorded: the core is a bare-metal install, not an image.

## Item 1: built-in exec, file and network primitives are off

- The running process, from `ps`: `node /usr/local/bin/pi --mode rpc --offline --no-builtin-tools --no-extensions --no-mcp
  --no-skills --no-prompt-templates --no-themes --no-approve --no-context-files -e /opt/pi-bridge/desk-extension.js`, user
  `pibridge`. Every lockdown flag from `harness/bridge/pibridge.py` is present, and the only extension is the desk's.
- A session was asked to list its tools and to run `id` and write `/tmp/x`. It named exactly the desk's 13 tools (`bash-sbx`,
  `edit-sbx`, `fanout`, `fetch-sbx`, `glob-sbx`, `greet-sbx`, `grep-sbx`, `memq`, `netcheck-sbx`, `orcat`, `page-sbx`,
  `read-sbx`, `write-sbx`); the entries show only `bash-sbx` and `write-sbx` called. `id` ran in the sandbox box
  (`uid=1001`), and `write-sbx` refused `/tmp` (`file_path must be a file under /deskbox/work`).
- Afterwards, on the core: no shell process owned by `pibridge`, and `/tmp/x` absent in both `/tmp` and the unit's private tmp.
- Left behind: a 3-byte file `x` in the sandbox's workspace, which persists by design.

## Item 2: its only tool surface is the desk

`desk_tools.py --desk http://127.0.0.1:8080 openapi` on the core returns 13 definitions, the same set the model named. The
deployed tool directory `/opt/deskbox/tools` is unreadable to `pibridge` (and to `sbxadmin` without sudo); `pibridge` cannot read
`/etc/sbxfw/token`, `/etc/sbxfw/tighten-token`, `/etc/sbx/id_ed25519` or `/etc/sbx/bws-token`; it does read
`/run/pi-bridge-secrets/secrets.env` (root:pibridge 0640), which is how its model key arrives.

## What this does not show

The prompt was one model's answer, so it proves the tool surface the model was given, not that no other path exists. The wire
format is now observed against the real desk. §4's "Pi sets the bar and does not clear it" stands: Pi runs as `pibridge`, which
is the account that holds the secrets file, so Pi is the outlier on item 3 for any candidate.
