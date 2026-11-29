#!/usr/bin/env python3
"""Generic sbx stub. Identical in every *-sbx tool dir (sync.py copies it; don't
symlink: the desk's bwrap only binds the tool's own directory). Pin with agent-desk -pin.

Forwards the desk's stdin JSON plus any declared input files (/deskbox/in/*,
base64) to the local sbx-broker over the unix socket the desk binds into this
sandbox, prints the tool's JSON, and writes returned files into /deskbox/out/.
Tool name = DESKBOX_TOOL minus a trailing "-sbx"; the full DESKBOX_TOOL goes along as
"caller", and the broker refuses a request whose caller is not "<tool>-sbx". The desk still validates
everything against tcs.yaml afterwards; the stub only refuses names/types the
desk would refuse anyway.

The socket, not TCP: this stub's contract says network:false, so there is no
network namespace to reach a loopback port from, and none is wanted. The only
route out of the job is the one path the contract declared.
"""
import base64
import http.client
import json
import os
import re
import socket
import stat
import sys

SOCKET = "/deskbox/broker.sock"
IN_DIR, OUT_DIR = "/deskbox/in", "/deskbox/out"
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")

# Rewritten by sync.py (stub_timeout) from the tool's tools.list budget: queue
# wait (300 s) + a retried reset (300 s) + the tool's own budget + 15 s + 30 s
# margin, which is the broker's own worst case. The literal here is that sum for
# a zero budget, the floor for a hand-copied stub; a timeout below it makes the
# client give up on a job the broker is still running, and the desk records a
# failure for work that succeeded.
CLIENT_TIMEOUT = 645

# What the broker's reason codes mean, in words the agent can act on. The broker sends only a code from its own
# fixed list, so nothing the sandbox wrote reaches this text.
HINTS = {
    "gate_refused": "the gate refused this URL: its host is not on the gate's allowlist, it is not a plain http(s) URL, "
                    "or the page redirected to a host that is not allowed. Do not retry the same URL.",
    "gate_unauthorized": "the gate rejected the sandbox's token. Ryan has to refresh it (sbx-fetch-gate); retrying will not help.",
    "gate_bad_request": "the gate could not use the request: check the url and settle values.",
    "gate_failed": "the gate reached the browser but the page load or fetch failed (an error page, a timeout, "
                   "a blocked site). Retrying later may work.",
    "gate_unreachable": "the sandbox could not reach the gate: browserbox on win11 is down or the firewall blocks it. "
                        "Retrying will not help until Ryan fixes it.",
    "tool_failed": "the tool exited with an error it did not describe.",
    "stdout_not_json": "the tool printed something that is not JSON.",
    "stdout_too_big": "the tool's output was too large.",
    "sandbox_timeout": "the tool ran past its time limit in the sandbox.",
    "bad_request": "the sandbox refused the request as malformed.",
    "lane_busy": "the sandbox is busy with other jobs and the wait ran out; try again shortly.",
    "sandbox_not_reset": "the sandbox is being reset after a failed reset; try again shortly.",
    "lockdown_failed": "the core could not lock the firewall down for a network job, so the job was not run.",
    "unknown_tool": "the sandbox has no such tool enabled; it may be switched off in the console.",
    "bwrap_failed": "the sandbox could not start the tool's isolation; this is a sandbox fault, not the input. Tell Ryan.",
    "killed_by_signal": "the tool was killed (out of memory or a crash). A smaller input may work.",
    "bad_output_files": "the tool returned output files the sandbox refused (bad names or too large).",
    "request_too_big": "the request (input plus files) is too large for the sandbox.",
    "ssh_failed": "the core could not reach the sandbox box. Retrying will not help until Ryan fixes it.",
    "bad_envelope": "the sandbox sent back a reply the core could not read; this is a sandbox fault. Tell Ryan.",
    "not_found": "the stub asked the broker for something it does not serve; the stub is out of date. Tell Ryan.",
    "bad_size": "the request size was missing or too large.",
    "caller_mismatch": "the broker refused the call: this stub's contract does not match the tool it asked for. Tell Ryan.",
    "job_key_error": "the core cannot read its job key, so no tool can run. Tell Ryan.",
    "bad_token": "the job's token did not verify; retrying the same call will not help. Tell Ryan if it repeats.",
    "token_store_full": "the core is refusing new jobs for a moment; try again shortly.",
    "token_replayed": "this job's token was already used; a job runs at most once. Start a new call.",
    "toollist_error": "the core cannot read its tool list, so no tool can run. Tell Ryan.",
}
REASON_RE = re.compile(r"^[a-z0-9_]{1,40}$")


class BrokerError(Exception):
    """The broker refused or failed the job; `reason` is its own code, checked against REASON_RE."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


class UnixConnection(http.client.HTTPConnection):
    """http.client over a unix socket; there is no address to resolve."""

    def __init__(self, path, timeout=150):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


caller = os.environ.get("DESKBOX_TOOL", "")
tool = caller[:-4] if caller.endswith("-sbx") else caller

try:
    payload = json.load(sys.stdin)
    files = {}
    if os.path.isdir(IN_DIR):
        for name in sorted(os.listdir(IN_DIR)):
            path = os.path.join(IN_DIR, name)
            if NAME_RE.fullmatch(name) and stat.S_ISREG(os.lstat(path).st_mode):
                with open(path, "rb") as f:
                    files[name] = base64.b64encode(f.read()).decode()
    # The desk's token for this run (agent-desk -job-key): HMAC over caller, job,
    # attempt and time that the broker recomputes. Absent variables go as empty
    # values and the broker refuses them; the stub never makes up a token.
    doc = {"tool": tool, "caller": caller, "input": payload, "files": files,
           "job_id": os.environ.get("DESKBOX_JOB_ID", ""),
           "attempt": int(os.environ.get("DESKBOX_ATTEMPT", "0") or 0),
           "ts": int(os.environ.get("DESKBOX_JOB_TS", "0") or 0),
           "mac": os.environ.get("DESKBOX_JOB_MAC", "")}
    body = json.dumps(doc).encode()
    conn = UnixConnection(SOCKET, timeout=CLIENT_TIMEOUT)
    try:
        conn.request("POST", "/run", body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        if resp.status != 200:
            reason = ""
            try:
                reason = json.loads(raw).get("error", "")
            except (ValueError, AttributeError):
                pass
            raise BrokerError(resp.status, reason if isinstance(reason, str) and REASON_RE.fullmatch(reason) else "")
    finally:
        conn.close()
    resp = json.loads(raw)
    # Check and decode everything first: a bad envelope must not leave half the output files on disk.
    if not isinstance(resp, dict) or "output" not in resp or not isinstance(resp.get("files"), dict):
        raise ValueError("bad envelope")
    decoded = {}
    for name, b64 in resp["files"].items():
        if not NAME_RE.fullmatch(name):
            raise ValueError("bad name")
        decoded[name] = base64.b64decode(b64, validate=True)
    for name, data in decoded.items():
        with open(os.path.join(OUT_DIR, name), "wb") as f:
            f.write(data)
    if resp["output"] is not None or not resp["files"]:
        json.dump(resp["output"], sys.stdout)  # output-file tools print nothing, like the originals
except BrokerError as e:
    if e.reason:
        print(f"sbx stub failed: {e.reason}: {HINTS.get(e.reason, 'the broker gave no further detail')}", file=sys.stderr)
    else:
        print(f"sbx stub failed: broker status {e.status}", file=sys.stderr)
    sys.exit(1)
except Exception as e:
    print(f"sbx stub failed: {type(e).__name__}", file=sys.stderr)
    sys.exit(1)
