# Remote desk access

Lets any harness on your tailnet use the desk's tools, with the same contract checks, broker, sandbox and firewall behind every
call, and one log line per request. It does not protect the core from the remote harness (`HARNESS-ADMISSION.md` §1 applies).

```
client on the tailnet --HTTP--> core's tailscale0 address :8081 (desk-remote) --> desk 127.0.0.1:8080
```

There is no token, no allowlist of IPs and no tunnel. `harness/remote/desk_remote.py` (`desk-remote.service`, account `deskremote`)
listens on the core's `tailscale0` address only, and accepts a request only from a tailnet address (100.64.0.0/10), which
Tailscale ties to a machine's key. Whoever can reach the core over the tailnet can use it, so narrow that with Tailscale's ACLs
(for example, allow only your own devices to reach the core on port 8081). Pi still uses the desk directly.

It serves only:

- `GET /openapi.json`: an OpenAPI 3.0 document for the allowed tools, generated from the desk's contracts (one `POST /tools/{name}`
  per tool with its input and output schemas, plus the job routes). Integrity pins, sandbox binds and timeouts are left out.
- `GET /tools`, `GET /tools/{name}`: filtered to the allowlist.
- `POST /tools/{name}?wait=` with `{"input": ..., "idempotency_key"?: ...}`. With no `wait` it holds the call 50 s, so most calls
  come back finished (`wait=0` returns the job at once; the cap is 55 s). Past the wait the answer is `202` and
  `GET /jobs/{id}/wait?timeout=` finishes it.
- `GET /jobs/{id}`, `/jobs/{id}/wait`, `/jobs/{id}/out/{file}`: only for jobs submitted from the same address. Every submit is
  stamped `meta.remote_client` = the caller's tailnet address (overwriting anything it sent), and a job is read back only when
  the desk's own record carries that address, so Pi's jobs are never readable. An `idempotency_key` is prefixed with the address.

Everything else (job listing, cancel, ack, batches, queue, status) is refused. A tool not on the allowlist answers 404, the same as
one that does not exist.

## Enable (on the core)

```sh
sudo nano /etc/sbx/remote.json     # {"tools": ["bash-sbx","read-sbx","write-sbx","edit-sbx","glob-sbx","grep-sbx"]}
sudo systemctl enable --now desk-remote
```

The list is the desk's tool names (`GET /tools`; the sandbox tools end in `-sbx`). It starts empty, so nothing is reachable until
you list some, and it is re-read on every request, so edits apply at once. `page-sbx` and `fetch-sbx` reach your signed-in browser
through the gate, and `fanout` spends money: add them deliberately.

## Use (from any machine on the tailnet)

Point the client at `http://<core's tailnet name>:8081`. A client that imports OpenAPI specs takes `/openapi.json`. Otherwise:

```sh
curl http://<core>:8081/tools
curl -H 'content-type: application/json' -d '{"input":{"name":"hi"}}' http://<core>:8081/tools/greet-sbx
```

A client written for the desk's own `:8080` can be pointed at this one by changing its URL, or by forwarding a local port:
`ssh`-free, with Tailscale only (for example `socat TCP-LISTEN:8080,fork TCP:<core>:8081`).

## Use with a local model

`llm_client.py` is a stdlib tool-calling loop for any OpenAI-compatible server (llama-server, started with `--jinja`). It reads the tools from `desk-remote`, lets the model call them, and prints the final answer. It ran Qwen against `write-sbx` and `read-sbx` end to end.

```
python llm_client.py --list
python llm_client.py "write hello.txt with 'hi', then read it back"
# --llm http://127.0.0.1:8080  --desk http://100.95.249.61:8081  --max-steps 12
```

## The log

`journalctl -u desk-remote -o cat` is one JSON line per request: `ts, client` (the caller's tailnet address), `method, path, tool,
job, status, bytes_in, bytes_out, ms, peer`. Bodies and results are never logged here; the request and result are in the desk's
job record (console, Activity tab).

Tests: `python3 -B -m unittest discover -s harness/remote`.
