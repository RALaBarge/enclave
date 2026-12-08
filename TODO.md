# Enclave: status, open work, decisions

Last updated 2026-12-06. `main` is the settled state; work happens on short-lived branches and is merged back. Other docs
refer to open items here by their bold name, not their number. This revision folded the findings doc's untracked plan
steps into Open (items 1-6) and recorded the model-set decision; the findings doc (2026-10-20) is otherwise historical.

## Where it stands

Core and sandbox run on two machines joined by a private cable: the core installed with `image/provision.sh`,
Pi built from pinned source and run under Node (`image/build-pi.sh`), the sandbox with `image/provision-sbx.sh` and the
bootstrap the core serves. `sbx-smoke-test` passes 32/32 on the core and `sbx-node-test` passes on the sandbox. A real model
prompt calls sandbox tools end to end, including `page` and `fetch` through the browserbox gate. The operator reaches the web UI
and the console through an SSH tunnel as `sbxadmin`.

The findings doc's plan steps 1 (Pi lockdown in pi-bridge) and 3 (rsync removed) are done but were unrecorded here; see Done.
Its steps 2, 5 and 9 and the admission verification are unconfirmed and are Open items 1-5.

## Open, roughly in order

1. **Deploy what is merged but not installed:** `fanout` (needs `keys.json` on the core, see `desk-tools/README.md`) and the
   inline-spill desk extension (`docs/INLINE-SPILL.md`).
2. **UI against real Pi:** chat is checked against real events (2026-11-24); Tree and Inspector are not. Directories: add
    `GET /dirs` so folders without sessions appear.
3. **Smoke test gaps (review J):** nothing proves a `-sbx` job itself has no network, and `check_listeners` looks at TCP only.
4. **Memory, follow-ups** (built and running on the core 2026-11-24, see Decisions "Memory"): label about 50 real windows for
    `harness/proposer/calibrate.py` (`calibrate.py export SESSION`); faster embeddings (the core's CPU has no AVX: about
    2.5 minutes for a 300-token entry). Open from the adversarial tests: an event the embedder refuses blocks Loom's embed queue
    (xfail; needs telling a refused input from a down embedder); nothing redacts a proposal the agent pushes through memq; a Loom
    reply past memq's output schema is passed through, not clipped (both expectedFailure in `desk-tools/memq/test_memq_adversarial.py`).
    Done 2026-11-24: Loom's `/log`, message tables, hooks and MCP server dropped; the proposer gets only its own key; Loom's
    `events` branch pushed; pi-bridge restarted on the new `server.py`.
5. **Request inspector raw view:** a recording proxy in the bridge that Pi's provider base URL points at, with `Authorization`
    redacted; also the raw feed for Loom and the fixtures for the Go runner.
6. **Go runner** (`docs/PI-FEATURES.md` build order), optional: a second engine to test next to Pi, not a replacement.
7. **Requesty:** needs a `models.json` provider entry with model IDs.
8. **Independent review** of the UI engine's sandboxing (Workers, view whitelist, CSP) and of the console's new Tools/Activity
    endpoints.
9. **Tests that cannot fail (review O):** a few tests assert the implementation's own constant or a cwd the test chose; see the
    2026-10-18 review report.
10. **More UI modules** (researched Oct 16): turn timeline; egress ledger (allow once/always/never from the firewall log);
    sandbox diff per turn; replay a turn against another model or profile; memory inspector; approval gate owned by the desk;
    cost/latency ledger; turn bundle export.
11. **Model-set timeout per job.** *Mostly present (checked 2026-12-06): `bash` already takes `timeout_ms` per call (max 100 s, kills the command's process group, and the bwrap pid namespace ends anything left); the other tools are short and fixed. Detaching a long job is not possible, since the job dies with its bwrap. What is left is a policy choice: raise `SBX_MAX_TIMEOUT` (120) and `bash`'s 100 s cap, which holds the serial lane longer.* Original note:  (idea from microsoft/FreeHand, reviewed 2026-12-05): today `sbx_broker.py` takes `timeout_s`
    from the tool's contract, clamped to `SBX_MAX_TIMEOUT` (120). Let the call carry an optional `timeout_s`, clamped to the
    contract's value and the broker maximum (raise the maximum for long jobs, the serial lane is held meanwhile). On timeout kill
    the job's whole process group on sbx, not only the top process (check what sbx does now). Tell the model in the tool
    description to detach long jobs and read their log later.

## Done (milestones)

- **2026-12-06:** desk-remote (`docs/REMOTE.md`): a harness on another machine uses the desk's tools through a tailnet-only
  HTTP proxy (superseded 2026-12-07: no token, tailnet membership is the gate; see `docs/REMOTE.md` and `WONTFIX.md`); per-client tool lists, ownership kept in the desk's job meta, one audit line per call;
  installed and enabled on the core with one client (`ryan-pc`), tools `*-sbx` only. Same day, checked and closed: RPC allowlist (F2,
  landed c385752, running on the core, and the smoke test's `pi-lockdown` check passes); finding F (lite-mode netns, gone with lite mode on
  2026-11-28); Pi admission items 1-2 (`docs/ADMISSION-PI.md`, run on the core); egress allow log (F10, entries seen in the core's kernel
  log); SETUP wording, `tools.list` comment and lockdown before every input (F6/F7, in `harness/bridge/server.py`); self-hosted weights
  (the LFM and gpt-oss files are deleted; Qwen4 for the local server sits outside the manifest); trimmed output (every shipped tool caps
  and marks its own output under 1 MiB, so `toobig` cannot occur for them).
- **Oct 15-23:** VM image pipeline (Packer + QEMU, since removed); pi-bridge; console firewall with session/build profiles; session lockdown
  through the gate's tighten-only token; desk tools track (DeskBox `-strict`, broker socket, signed job tokens, tools adapter);
  web UI engine; Bitwarden Secrets Manager; Tailscale and bridge peers (off by default); tools moved to DeskboxTools; first
  full-mode cutover with the sandbox on its own box.
- **Nov 14-15:** core moved to bare metal; Pi under Node (the sandbox-class CPUs lack SSE4.2, so Pi's Bun binary cannot run);
  sandbox `install` verb and the core-served bootstrap; security review fixes (secrets in `/run`, broker locks the firewall
  before `net` jobs, forwarding only after nftables loads, and more); Atlas.
- **Undated (recorded 2026-12-06):** Pi lockdown in pi-bridge (findings F1/F3/F4): the bridge starts every Pi with
  `PI_LOCKDOWN` and refuses a Pi other than `PI_VERSION` (`harness/bridge/pibridge.py`). Verification against a booted image is
  Open, "Pi admission evidence".
- **Nov 21:** `fanout` desk tool. **Nov 28:** `orcat` desk tool (read-only OpenRouter model catalog, credits and generation-cost lookups); sandbox reset measured at about 65 s (63 s the box rebooting); pi-bridge reattaches across a clean restart too (SIGTERM detaches, Pi keeps running); gate refusals from `page` and `fetch` reach the agent as fixed reasons (`gate_refused`, `gate_unreachable`, ...) with a hint; Windows launcher, QEMU/Packer VM images and lite mode removed (`image/setup-core.sh` replaces `setup-lite.sh`).
- **Nov 24:** memory (Loom event ledger and review queue, `loomship`, proposer with a calibration set, `memq`, the console's Memory tab); operator UI (SSH tunnel for `sbxadmin`; chat with thinking and a tool-call column;
  console mode from `SBX_HOST`, Tools code view, Activity tab); page/fetch back on; branches merged and cleaned.
- **2026-12-06 (bookkeeping revision):** findings doc's untracked plan steps folded into Open (items 1-6); model-set decision
  recorded in Decisions; Pi lockdown milestone recorded above.

Review findings from 2026-10-18 closed since: A (stub timeout sized from the contract), B/C (rsync tool removed), D, E, G (bind destinations under `/deskbox/tool` refused, pinned DeskBox), H (separate gate groups), I (smoke test reads the bridge's real groups), K, L, M, N, P. Finding F closed 2026-12-06 (lite mode, removed).

## Decisions

| Decision | Answer |
|---|---|
| Gateway type | Network-level gateway (routing + allowlist), not an application proxy |
| Where it runs | Two machines on a private cable; the QEMU VM path and lite mode were removed (2026-11-28) |
| Web UI | Our own, small, no build step |
| Firewall console as a UI module | Dropped (branch deleted 2026-11-24): the bridge would have had to proxy the console with its token, letting Pi edit its own firewall |
| Model set | No model list (2026-10-21): any OpenAI-compatible provider is allowed; the provider set is the set of API keys stored in Bitwarden, and `set_model` is open. Self-hosted weights still carry the provenance rule (Open, "Self-hosted weight provenance"). The findings doc's plan step 8 body still describes an allowlist; this decision supersedes it. |
| Loom format | Append-only `events` (one per Pi session-file entry; fixed columns plus the harness's own JSON) and content-addressed `blobs` in SQLite, `POST /events` acked after commit, ingest only through a socket or token (2026-11-24). Redact before storing, recording the redactor version; the only edit is a scrub when better rules find a secret. Tool output is stored marked untrusted: never embedded, never recalled. Embed your prompts and the final assistant text, in a rebuildable index tagged with the embedding model. Delete by tombstone, plus a purge. Replaces `/log` (nothing else uses it) |
| Memory (memgate) | 2026-11-24, built the same day. Nothing enters memory without Ryan's review. Recall only on request (`memq search`), never added to a session automatically. Proposals (from a session-end proposer that reads only Ryan's prompts and the final assistant text, or pushed by hand or by the agent) go to a `proposals` queue in Loom with links to their source events. The console's Memory tab (operator token; the bridge cannot reach it) accepts, edits or rejects them and only changes their state. A `memq` tool (`push`, `pop`, `list`), run by Ryan on the core or by the agent as a desk tool, is the only writer to memory: `pop` moves accepted entries in. The raw event log is never recalled |
| Sandbox reset | None (2026-12-06): a reboot per job takes about 65 s, so jobs run in individual `bwrap`s on the box as it was left, with only `/var/lib/sbx-work` writable and persisting. `SBX_RESET_CMD` stays empty. Revisit when security requires it (a reset only helps against a `bwrap` escape that persists on disk) or when the sandbox boots from the core (PXE, read-only root) |
| Interpreter pin | None (2026-12-06): `interpreter_sha256` goes stale on every python3 upgrade and would refuse every tool call until re-pinned. The tools' `run_sha256` pins and the push manifest stay |
| Secrets | Bitwarden Secrets Manager; read-only access token on the core; model keys in `/run`; the gate token only in the page/fetch tool directories |
| Peers | Keep, off by default |
| Pi | Kept (2026-11-24). Pi stays the harness; other harnesses (the Go runner included) may be tested beside it, each through `docs/HARNESS-ADMISSION.md`. A harness on another machine uses the desk through desk-remote instead (2026-12-06): it runs elsewhere, so it is trusted to the extent its tool calls are bounded, and gets a token, a tool allowlist and a log line per call, not admission. `docs/REMOTE.md` |
| MCP | Declined (2026-10-18): it does not move the enforcement floor (contract + bwrap + the machine split) and makes the tool surface runtime prompt text instead of pinned files. Harness adapters generate from the desk's `GET /tools` |
| Where tools live | DeskboxTools, checked out as `tools/`; the desk is the only executor; core-only tools that need a secret go in `desk-tools/` |
| Console access to the desk | Reads contracts (0640, group `sbxconsole`) and the desk's `/jobs`; never the stubs (0700: reading one is enough to run it past its contract) |
| Repository | Public (`RALaBarge/enclave`); docs and the Atlas keep LAN and tailnet addresses out |
| Licence | MIT, as is DeskBox |
