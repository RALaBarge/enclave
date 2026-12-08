# WONTFIX

Findings from hostile reviews (2026-12-08, `meta/muse-ember`) that were checked
and deliberately left as they are, with the reason. Fixed findings are not
listed; they have tests next to the code they changed.

## Design decisions

- **Loopback services trust local processes (Enclave review #1).** Desk,
  pi-bridge, Loom and Ollama listen on 127.0.0.1 without a credential. The core
  is a single-user VM and the untrusted code runs on the other VM. A local
  token would only move the secret into the same account's files. The
  `loom` and `ollama` service accounts are not a boundary this design relies on.
  Revisit if anything untrusted ever runs on the core.
- **desk-remote has no token (#2).** Tailnet membership is the gate, by
  decision of 2026-12-07 (`docs/REMOTE.md`). Ownership is by client IP; devices
  that share an address share jobs. The tailnet ACL is where a device is
  excluded. The old TODO line that promised tokens is corrected.
- **A clean bridge restart leaves Pi running (#4).** `detach_all` keeps
  FIFO-attached sessions alive on purpose, so a bridge upgrade does not kill
  work in progress; the next bridge reattaches. A session it cannot reattach is
  reported dead with the reason, and the operator is told to stop the process.
  The recorded pid is not signalled because a recycled pid would kill an
  innocent process. Stopping the bridge is not a containment step; lockdown is.
- **The session gate is optional (#7).** `--gate-socket` and
  `SBX_GATE_SOCKET` default to off so the pieces run in tests and on a bench.
  The shipped units set both. A unit edited to drop them is the operator's
  doing, and the firewall profile is still what contains a session.
- **Bootstrap fetches over HTTP from the core (#14).** `sbx-bootstrap.sh` runs
  once, typed by hand on the sandbox over the private cable to the core. Pinning
  a hash in the typed command would be better; it is on the list, not a defect
  of the running system.
- **`fanout`'s `cli` backend (#15)** runs the operator's own Claude binary on
  the core as a desk tool by design; it is off unless configured.
- **Console policy parse errors need a hand edit (#18).** A corrupt
  `policy.json` stops the console from loading it, loudly. Silently falling
  back to a default would drop the operator's rules without saying so.
- **Peers' pure-Python X25519 is not constant time**; peers are off by default
  and timing over a tailnet is not practical.

## Not yet looked at

Enclave review items #11 (core and sandbox `tools.list` divergence), #12 (file
endpoint TOCTOU), #13 (`sbx-sync-models` taking a lockdown) and #16 (stale
deployed tools) were not checked.
