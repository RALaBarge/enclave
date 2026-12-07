# Remote desk access

Lets any harness on another machine use the desk's tools, with the same contract checks, broker, sandbox and firewall behind
every call, and one log line per request. It does not protect the core from the remote harness (`HARNESS-ADMISSION.md` §1
applies): a remote harness is trusted to the extent its tool calls are bounded, not itself.

```
remote harness --HTTP+bearer--> localhost:8081 ==SSH -L as sbxremote==> core 127.0.0.1:8081 (desk-remote) --> desk :8080
```

`harness/remote/desk_remote.py` is the proxy (`desk-remote.service`, account `deskremote`, loopback only). Pi still uses the
desk directly. The proxy allows only:

- `GET /tools`, `GET /tools/{name}`: filtered to the allowlist.
- `POST /tools/{name}?wait=` with `{"input": ..., "idempotency_key"?: ...}`: `wait` capped at 55 s.
- `GET /jobs/{id}`, `/jobs/{id}/wait`, `/jobs/{id}/out/{file}`: only for jobs that same client submitted. The proxy stamps
  every submit with `meta.remote_client` (overwriting anything the caller sent) and reads a job back only when the desk's own
  record carries the asking client's name, so ownership survives a proxy restart and Pi's jobs are never readable. A client's
  `idempotency_key` is prefixed with its name, so one client cannot be handed another's job.

- `GET /openapi.json`: an OpenAPI 3.0 document for exactly the tools this client may call, generated from the desk's contracts (one
  `POST /tools/{name}` per tool with its input and output schemas, plus the job routes). Contract internals (integrity pins, sandbox
  binds, timeouts) are left out. Needs the bearer token like everything else.

A `POST` with no `?wait=` holds the connection for 50 s, so most calls come back finished and a client that knows nothing about
polling still works; pass `wait=0` to get the job back at once. Past the wait the answer is `202` with the job, and
`GET /jobs/{id}/wait` finishes it.

Everything else (job listing, cancel, ack, batches, queue, status) is refused. A tool not on the allowlist answers 404, the same
as one that does not exist. It is the desk's API unchanged, so a harness needs only: list `/tools`, read each contract, POST.

## Enable (on the core)

```sh
sudo nano /etc/sbx/remote.json        # {"tools": ["bash-sbx","read-sbx","write-sbx","edit-sbx","glob-sbx","grep-sbx"], "clients": {}}
sudo desk-remote add laptop           # prints the token once; only its sha256 is stored
sudo desk-remote add ci --tools read-sbx,grep-sbx   # a client limited to part of the list
sudo systemctl enable --now desk-remote
echo '<client public key>' | sudo tee -a /home/sbxremote/.ssh/authorized_keys   # dir 700, file 600, owned by sbxremote
```

Tool names are the desk's (`GET /tools`), so the sandbox tools end in `-sbx`. `tools` is the ceiling for every client and starts
empty, so nothing is reachable until you list some; a client added with `--tools` (`client_tools` in the file) gets only the
overlap. Leave `fanout` (spends money) and `memq` off unless wanted.
The file is re-read on every request: add, revoke and allowlist edits apply at once (`desk-remote revoke laptop`).

## Use (on the other machine)

```sh
ssh -N -L 8081:127.0.0.1:8081 sbxremote@<core>
curl -H "Authorization: Bearer dr_..." http://localhost:8081/tools
curl -H "Authorization: Bearer dr_..." -H 'content-type: application/json' \
     -d '{"input":{"name":"hi"}}' 'http://localhost:8081/tools/greet-sbx?wait=45s'
```

A `202` or `queued`/`running` status means poll `/jobs/{id}/wait?timeout=45s` until it ends (see `harness/bridge/desk-extension.js`
for the reference loop). Data goes in with the request and results come back the same way; any network a job uses is the sandbox's
own, through the core's firewall as for Pi.

## Pointing a client at it

Any client that imports an OpenAPI spec or a tool server needs only the tunnel's base URL, the spec path and the token:
base `http://localhost:8081`, spec `/openapi.json`, auth `Bearer dr_...`. No shim per client. A client that cannot import specs
can still call the same two routes by hand (`GET /tools`, `POST /tools/{name}`).

## The log

`journalctl -u desk-remote -o cat` is one JSON line per request: `ts, client, method, path, tool, job, status, bytes_in,
bytes_out, ms, peer`. Bodies, results and tokens are never logged here; the request and result are in the desk's job record
(console, Activity tab). Failed logins are logged with `client: null`.

Tests: `python3 -B -m unittest discover -s harness/remote`.
