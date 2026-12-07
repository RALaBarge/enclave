#!/usr/bin/env python3
"""desk-remote: let a harness on another machine use the desk's tools, with a log of every call.

A small authenticating proxy in front of the desk (agent-desk, 127.0.0.1:8080). Pi keeps talking to the desk directly; a
remote harness reaches this instead, over an SSH tunnel (account sbxremote, see image/setup-core.sh). It does not protect
anything the desk does not already protect: the contract check, the broker, the sandbox and the firewall all still sit
behind every call. What it adds is a bearer token per client (revocable on its own), a tool allowlist, only the routes a
tool-calling harness needs, a job-ownership check, and one JSON log line per request on stdout (journald).

  desk_remote.py serve [--listen 127.0.0.1:8081] [--desk http://127.0.0.1:8080] [--config /etc/sbx/remote.json]
  desk_remote.py open NAME [--tools a,b]   serve the --open-listen port as client NAME with no token (for clients that cannot send one)
  desk_remote.py close                      stop serving it
  desk_remote.py add NAME [--tools a,b]   new client; prints its token once, stores only the sha256; --tools narrows it
  desk_remote.py revoke NAME
  desk_remote.py list

Config (JSON, re-read on every request, so add/revoke/allowlist edits need no restart):
  {"tools": ["bash-sbx", ...], "clients": {"name": "<sha256 hex of the token>"}, "client_tools": {"name": ["bash-sbx"]}}
"tools" is the ceiling for everyone; an empty or absent list allows nothing. A client listed in "client_tools" gets only
the overlap of its own list and the ceiling; a client not listed there gets the whole ceiling.
"open_client": "NAME" makes the --open-listen port (loopback, for an SSH forward) answer every request as NAME with no token. It
is no weaker than the desk's own unauthenticated 127.0.0.1:8080, which every process on the core can already reach, and it is
narrower: the allowlist, the audit line and job ownership all apply. Absent, that port answers 401. Request bodies and results are NOT logged here (the desk's own job
record, shown in the console's Activity tab, holds those); the log has client, route, tool, job id, status, sizes, ms.
"""
import argparse
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DEFAULT_CONFIG = "/etc/sbx/remote.json"
MAX_REQUEST = 1 << 20      # request body
MAX_RESPONSE = 8 << 20     # what is relayed back
MAX_WAIT_S = 55            # the desk's own cap on ?wait= / ?timeout=
UPSTREAM_TIMEOUT = 70
MAX_JOBS_TRACKED = 20000
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
JOB_RE = re.compile(r"^job-[A-Za-z0-9]{1,60}$")      # the desk's ids; keeps /jobs/wait-any (every client's jobs) out
FILE_RE = re.compile(r"^[A-Za-z0-9_.\-/]{1,200}$")
TOKEN_PREFIX = "dr_"

DEFAULT_WAIT = "50s"       # a POST without ?wait= holds the connection this long, so most calls come back finished
OPENAPI_TTL_S = 15
_lock = threading.Lock()
_openapi_cache = {}
# job id -> client, a cache of ownership already confirmed. The record of truth is the desk's own job: every submit goes
# in with meta.remote_client set by this proxy (any value the caller sent is overwritten), and a job is read back only
# when the desk says it carries the asking client's name. So ownership survives a restart of this proxy, and a job Pi or
# another client ran is 404 here.
_jobs = OrderedDict()
META_KEY = "remote_client"


def log(**kw):
    kw["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    sys.stdout.write(json.dumps(kw, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _names(v):
    return [t for t in v if isinstance(t, str)] if isinstance(v, list) else []


def load_config(path):
    empty = {"tools": [], "clients": {}, "client_tools": {}, "open_client": None}
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return empty
    if not isinstance(doc, dict):
        return empty
    clients, narrow = doc.get("clients"), doc.get("client_tools")
    oc = doc.get("open_client")
    return {
        "open_client": oc if isinstance(oc, str) and NAME_RE.match(oc) else None,
        "tools": _names(doc.get("tools")),
        "clients": {k: v for k, v in clients.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(clients, dict) else {},
        "client_tools": {k: _names(v) for k, v in narrow.items() if isinstance(k, str)}
        if isinstance(narrow, dict) else {},
    }


def allowed_tools(cfg, client):
    """The ceiling, narrowed by the client's own list when it has one."""
    ceiling = set(cfg["tools"])
    own = cfg["client_tools"].get(client)
    return ceiling if own is None else ceiling & set(own)


def save_config(path, doc):
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".remote.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, sort_keys=True)
            f.write("\n")
        try:
            st = os.stat(path)
            os.chmod(tmp, st.st_mode & 0o777)
            os.chown(tmp, st.st_uid, st.st_gid)
        except (OSError, AttributeError):
            os.chmod(tmp, 0o640)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def authenticate(cfg, header):
    """Client name for an Authorization header, else None. Compares every stored hash, so timing does not say which."""
    if not header or not header.startswith("Bearer "):
        return None
    given = token_hash(header[7:].strip())
    found = None
    for name, stored in cfg["clients"].items():
        if hmac.compare_digest(given, stored):
            found = name
    return found


def job_schema(result):
    """The desk's job record; `result` is the tool's output schema when the contract gives one."""
    return {"type": "object", "properties": {
        "id": {"type": "string"},
        "tool": {"type": "string"},
        "status": {"type": "string", "enum": ["queued", "running", "done", "failed", "cancelled"],
                   "description": "done: result holds the output. queued or running: poll GET /jobs/{id}/wait."},
        "result": result or {},
        "error": {"type": "string"},
        "created": {"type": "string"}, "started": {"type": "string"}, "finished": {"type": "string"}}}


def build_openapi(contracts):
    """OpenAPI 3.0 for the tools in `contracts` (name -> the desk's contract). One POST per tool, generated from the contract's
    own input and output schemas, plus the job routes a slow call needs. Nothing about the contract's integrity pins,
    sandbox binds or timeouts is carried over."""
    err = {"description": "An error", "content": {"application/json": {"schema": {
        "type": "object", "properties": {"error": {"type": "string"}, "violations": {"type": "array", "items": {"type": "string"}}}}}}}
    wait_param = {"name": "wait", "in": "query", "required": False, "schema": {"type": "integer", "minimum": 0,
                  "maximum": MAX_WAIT_S, "default": int(DEFAULT_WAIT[:-1])},
                  "description": "Seconds to hold the connection for the result. 0 returns at once with status queued."}
    paths = {}
    for name in sorted(contracts):
        c = contracts[name]
        schema = c.get("input") if isinstance(c.get("input"), dict) else {"type": "object"}
        out = ((c.get("output") or {}).get("schema")) if isinstance(c.get("output"), dict) else None
        op_id = re.sub(r"[^A-Za-z0-9_]", "_", name)
        paths["/tools/" + name] = {"post": {
            "operationId": op_id, "tags": ["tools"], "summary": name,
            "description": (c.get("summary") or "").strip() + "\n\nReturns the job. status \"done\" means result is the tool's "
                           "output; \"queued\" or \"running\" means call GET /jobs/{id}/wait until it ends.",
            "parameters": [wait_param],
            "requestBody": {"required": True, "content": {"application/json": {"schema": {
                "type": "object", "required": ["input"], "properties": {
                    "input": schema,
                    "idempotency_key": {"type": "string", "description": "Repeating a key returns the first job instead of running again."}}}}}},
            "responses": {"200": {"description": "The job, finished", "content": {"application/json": {"schema": job_schema(out)}}},
                          "202": {"description": "The job is still queued or running", "content": {"application/json": {"schema": job_schema(None)}}},
                          "400": err, "401": err, "404": err}}}
    job_id = {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}
    paths["/jobs/{id}"] = {"get": {"operationId": "get_job", "tags": ["jobs"], "summary": "A job's current state",
                                   "parameters": [job_id], "responses": {
                                       "200": {"description": "The job", "content": {"application/json": {"schema": job_schema(None)}}},
                                       "404": err}}}
    paths["/jobs/{id}/wait"] = {"get": {"operationId": "wait_job", "tags": ["jobs"],
                                        "summary": "Hold until the job ends, up to timeout seconds",
                                        "parameters": [job_id, {"name": "timeout", "in": "query", "required": False,
                                                                "schema": {"type": "integer", "minimum": 1, "maximum": MAX_WAIT_S, "default": 25}}],
                                        "responses": {"200": {"description": "The job, ended or not yet",
                                                              "content": {"application/json": {"schema": job_schema(None)}}}, "404": err}}}
    return {"openapi": "3.0.3",
            "info": {"title": "Enclave desk tools", "version": "1",
                     "description": "The desk's tools for this client. Each call is checked against the tool's contract on the way in and out, and runs in the sandbox."},
            "servers": [{"url": "/"}],
            "components": {"securitySchemes": {"bearer": {"type": "http", "scheme": "bearer"}}},
            "security": [{"bearer": []}], "paths": paths}


def clamp_wait(query, default=None):
    """Re-emit only wait/timeout, as a duration the desk accepts, capped. Everything else in the query is dropped."""
    out = []
    if default and "wait" not in query and "timeout" not in query:
        out.append(("wait", default))
    for key in ("wait", "timeout"):
        for raw in query.get(key, [])[:1]:
            m = re.fullmatch(r"(\d{1,4})(ms|s|m)?", raw)
            if not m:
                continue
            n, unit = int(m.group(1)), m.group(2) or "s"
            secs = n / 1000 if unit == "ms" else n * 60 if unit == "m" else n
            out.append((key, "%ds" % min(max(int(secs), 0), MAX_WAIT_S)))
    return urllib.parse.urlencode(out)


class Handler(BaseHTTPRequestHandler):
    server_version = "desk-remote"
    protocol_version = "HTTP/1.1"
    config_path = DEFAULT_CONFIG
    desk = ("127.0.0.1", 8080)
    open_port = False          # the tokenless listener: its identity is the config's open_client

    def log_message(self, *a):
        pass

    # -- plumbing ---------------------------------------------------------------------------------------------
    def _send(self, status, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)
        self._status, self._out = status, len(data)

    def _deny(self, status, code):
        self.close_connection = True      # a refused request's body may be unread; do not reuse the connection
        self._send(status, {"error": code})

    def _upstream(self, method, path, body=None):
        conn = http.client.HTTPConnection(*self.desk, timeout=UPSTREAM_TIMEOUT)
        try:
            headers = {"Accept": "application/json"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read(MAX_RESPONSE + 1)
            return resp.status, resp.getheader("Content-Type") or "application/json", data
        finally:
            conn.close()

    def _handle(self, method):
        t0 = time.monotonic()
        self._status, self._out, self._in = 0, 0, 0
        self._tool = self._job = None
        client = None
        try:
            cfg = load_config(self.config_path)
            if self.open_port:
                client = cfg["open_client"]
            else:
                client = authenticate(cfg, self.headers.get("Authorization"))
            if client is None:
                return self._deny(401, "unauthorized")
            self._route(method, cfg, client)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # never leak internals to the caller
            log(level="error", client=client, error=type(e).__name__, detail=str(e)[:200])
            try:
                self._deny(502, "desk_unreachable" if isinstance(e, OSError) else "internal")
            except OSError:
                pass
        finally:
            log(client=client, method=method, path=self.path.split("?", 1)[0][:200], tool=self._tool, job=self._job,
                status=self._status, bytes_in=self._in, bytes_out=self._out,
                ms=int((time.monotonic() - t0) * 1000), peer=self.client_address[0])

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_DELETE(self):
        self._handle("DELETE")

    do_PUT = do_PATCH = do_DELETE

    # -- routes -----------------------------------------------------------------------------------------------
    def _route(self, method, cfg, client):
        url = urllib.parse.urlsplit(self.path)
        parts = [urllib.parse.unquote(p) for p in url.path.strip("/").split("/")]
        query = urllib.parse.parse_qs(url.query)
        allowed = allowed_tools(cfg, client)

        if method == "GET" and parts == ["openapi.json"]:
            return self._send(200, self._openapi(allowed))

        if method == "GET" and parts == ["tools"]:
            status, ctype, data = self._upstream("GET", "/tools")
            try:
                listed = json.loads(data)
                if status != 200 or not isinstance(listed, list):
                    raise ValueError
            except ValueError:
                return self._deny(502, "bad_desk_reply")
            keep = [t for t in listed if (t if isinstance(t, str) else (t or {}).get("name")) in allowed]
            return self._send(200, keep)

        if len(parts) == 2 and parts[0] == "tools":
            name = parts[1]
            if not NAME_RE.match(name):
                return self._deny(400, "bad_tool_name")
            self._tool = name
            if name not in allowed:
                return self._deny(404, "not_found")      # same answer as a tool that does not exist
            if method == "GET":
                return self._relay(*self._upstream("GET", "/tools/" + name))
            if method == "POST":
                return self._submit(name, query, client)
            return self._deny(405, "method_not_allowed")

        if method == "GET" and len(parts) >= 2 and parts[0] == "jobs" and JOB_RE.match(parts[1]):
            job = parts[1]
            self._job = job
            first = None
            with _lock:
                known = _jobs.get(job) == client
            if not known:
                first = self._upstream("GET", "/jobs/" + job)
                if not self._owned_by(first, client):
                    return self._deny(404, "not_found")
                self._remember(job, client)
            if len(parts) == 2:
                return self._relay(*(first or self._upstream("GET", "/jobs/" + job)))
            if parts[2:] == ["wait"]:
                q = clamp_wait(query)
                return self._relay(*self._upstream("GET", "/jobs/%s/wait%s" % (job, "?" + q if q else "")))
            if parts[2] == "out" and len(parts) > 3:
                rel = "/".join(parts[3:])
                if not FILE_RE.match(rel) or ".." in rel.split("/") or rel.startswith("/"):
                    return self._deny(400, "bad_path")
                return self._relay(*self._upstream("GET", "/jobs/%s/out/%s" % (job, urllib.parse.quote(rel))))
        return self._deny(404, "not_found")

    def _openapi(self, allowed):
        """The spec for exactly the tools this client may call, built from the desk's contracts (cached briefly)."""
        key = tuple(sorted(allowed))
        now = time.monotonic()
        with _lock:
            hit = _openapi_cache.get(key)
        if hit and now - hit[0] < OPENAPI_TTL_S:
            return hit[1]
        contracts = {}
        for name in key:
            status, _ctype, data = self._upstream("GET", "/tools/" + name)
            if status == 200:
                try:
                    c = json.loads(data)
                except ValueError:
                    continue
                if isinstance(c, dict):
                    contracts[name] = c
        spec = build_openapi(contracts)
        with _lock:
            _openapi_cache[key] = (now, spec)
        return spec

    def _submit(self, name, query, client):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_REQUEST:
            return self._deny(413 if n > MAX_REQUEST else 400, "bad_size")
        raw = self.rfile.read(n)
        self._in = len(raw)
        try:
            doc = json.loads(raw)
        except ValueError:
            return self._deny(400, "bad_json")
        if not isinstance(doc, dict):
            return self._deny(400, "bad_json")
        meta = doc.get("meta")
        doc["meta"] = dict(meta) if isinstance(meta, dict) else {}
        doc["meta"][META_KEY] = client            # the caller cannot choose its own owner
        key = doc.get("idempotency_key")
        if isinstance(key, str) and key:
            doc["idempotency_key"] = client + ":" + key     # one client's key must not return another's job
        q = clamp_wait(query, DEFAULT_WAIT)
        status, ctype, data = self._upstream("POST", "/tools/%s%s" % (name, "?" + q if q else ""),
                                             json.dumps(doc).encode("utf-8"))
        if status in (200, 201, 202):
            try:
                job = json.loads(data).get("id")
            except (ValueError, AttributeError):
                job = None
            if isinstance(job, str) and JOB_RE.match(job):
                self._job = job
                self._remember(job, client)
        return self._relay(status, ctype, data)

    @staticmethod
    def _owned_by(reply, client):
        status, _ctype, data = reply
        if status != 200:
            return False
        try:
            meta = json.loads(data).get("meta")
        except (ValueError, AttributeError):
            return False
        return isinstance(meta, dict) and meta.get(META_KEY) == client

    @staticmethod
    def _remember(job, client):
        with _lock:
            _jobs[job] = client
            while len(_jobs) > MAX_JOBS_TRACKED:
                _jobs.popitem(last=False)

    def _relay(self, status, ctype, data):
        if len(data) > MAX_RESPONSE:
            return self._deny(502, "reply_too_large")
        self._send(status, data, ctype if ctype.startswith(("application/json", "text/plain")) else "application/octet-stream")


# -- admin commands -------------------------------------------------------------------------------------------
def cmd_add(path, name, tools=None):
    if not NAME_RE.match(name):
        sys.exit("client name: letters, digits, _ and - only")
    cfg = load_config(path)
    if name in cfg["clients"]:
        sys.exit("client %s exists; revoke it first to reissue" % name)
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    cfg["clients"][name] = token_hash(token)
    if tools is not None:
        bad = [t for t in tools if not NAME_RE.match(t)]
        if bad:
            sys.exit("bad tool name: %s" % bad[0])
        cfg["client_tools"][name] = sorted(set(tools))
    save_config(path, cfg)
    print(token)
    print("(shown once; only its sha256 is stored)", file=sys.stderr)


def cmd_open(path, name, tools=None):
    if not NAME_RE.match(name):
        sys.exit("client name: letters, digits, _ and - only")
    cfg = load_config(path)
    if name in cfg["clients"]:
        sys.exit("%s is a token client; pick another name for the tokenless one" % name)
    cfg["open_client"] = name
    if tools is not None:
        cfg["client_tools"][name] = sorted(set(tools))
    save_config(path, cfg)


def cmd_close(path):
    cfg = load_config(path)
    name, cfg["open_client"] = cfg["open_client"], None
    if name:
        cfg["client_tools"].pop(name, None)
    save_config(path, cfg)


def cmd_revoke(path, name):
    cfg = load_config(path)
    if cfg["clients"].pop(name, None) is None:
        sys.exit("no client %s" % name)
    cfg["client_tools"].pop(name, None)
    save_config(path, cfg)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default=os.environ.get("DESK_REMOTE_CONFIG", DEFAULT_CONFIG))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--listen", default="127.0.0.1:8081")
    s.add_argument("--desk", default="http://127.0.0.1:8080")
    s.add_argument("--open-listen", help="a second loopback port that serves the config's open_client with no token")
    add = sub.add_parser("add")
    add.add_argument("name")
    add.add_argument("--tools", help="comma-separated tools this client may use (within the config's ceiling)")
    sub.add_parser("revoke").add_argument("name")
    op = sub.add_parser("open")
    op.add_argument("name")
    op.add_argument("--tools")
    sub.add_parser("close")
    sub.add_parser("list")
    a = ap.parse_args(argv)
    if a.cmd == "add":
        return cmd_add(a.config, a.name, a.tools.split(",") if a.tools else None)
    if a.cmd == "revoke":
        return cmd_revoke(a.config, a.name)
    if a.cmd == "open":
        return cmd_open(a.config, a.name, a.tools.split(",") if a.tools else None)
    if a.cmd == "close":
        return cmd_close(a.config)
    if a.cmd == "list":
        cfg = load_config(a.config)
        print("tools:", ", ".join(cfg["tools"]) or "(none: nothing is allowed)")
        print("open (tokenless) client:", cfg["open_client"] or "(none)")
        for c in sorted(cfg["clients"]):
            own = cfg["client_tools"].get(c)
            print("client %s: %s" % (c, "all of the above" if own is None else ", ".join(own) or "(no tools)"))
        if not cfg["clients"]:
            print("clients: (none)")
        return
    host, _, port = a.listen.rpartition(":")
    if host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit("desk-remote listens on loopback only; the way in is the SSH tunnel")
    u = urllib.parse.urlsplit(a.desk)
    Handler.config_path = a.config
    Handler.desk = (u.hostname, u.port or 80)
    if a.open_listen:
        ohost, _, oport = a.open_listen.rpartition(":")
        if ohost not in ("127.0.0.1", "localhost", "::1"):
            sys.exit("the open listener is loopback only")
        osrv = ThreadingHTTPServer((ohost, int(oport)), type("OpenHandler", (Handler,), {"open_port": True}))
        osrv.daemon_threads = True
        threading.Thread(target=osrv.serve_forever, daemon=True).start()
    srv = ThreadingHTTPServer((host, int(port)), Handler)
    srv.daemon_threads = True
    log(level="info", msg="listening", listen=a.listen, open_listen=a.open_listen, desk=a.desk, config=a.config)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
