#!/usr/bin/env python3
"""desk-remote: let a harness on another machine use the desk's tools, with a log of every call.

A small authenticating proxy in front of the desk (agent-desk, 127.0.0.1:8080). Pi keeps talking to the desk directly; a
remote harness reaches this instead, over an SSH tunnel (account sbxremote, see image/setup-core.sh). It does not protect
anything the desk does not already protect: the contract check, the broker, the sandbox and the firewall all still sit
behind every call. What it adds is a bearer token per client (revocable on its own), a tool allowlist, only the routes a
tool-calling harness needs, a job-ownership check, and one JSON log line per request on stdout (journald).

  desk_remote.py serve [--listen 127.0.0.1:8081] [--desk http://127.0.0.1:8080] [--config /etc/sbx/remote.json]
  desk_remote.py add NAME        new client; prints its token once, stores only the sha256
  desk_remote.py revoke NAME
  desk_remote.py list

Config (JSON, re-read on every request, so add/revoke/allowlist edits need no restart):
  {"tools": ["bash", "read", ...], "clients": {"name": "<sha256 hex of the token>"}}
An empty or absent "tools" list allows nothing. Request bodies and results are NOT logged here (the desk's own job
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
JOB_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
FILE_RE = re.compile(r"^[A-Za-z0-9_.\-/]{1,200}$")
TOKEN_PREFIX = "dr_"

_lock = threading.Lock()
# job id -> client that submitted it. A client may read only its own jobs, so one harness cannot read what Pi or
# another harness ran. Lost on restart: a job polled after a restart answers 404 and the caller resubmits.
_jobs = OrderedDict()


def log(**kw):
    kw["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    sys.stdout.write(json.dumps(kw, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def load_config(path):
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except (OSError, ValueError):
        return {"tools": [], "clients": {}}
    if not isinstance(doc, dict):
        return {"tools": [], "clients": {}}
    tools = doc.get("tools")
    clients = doc.get("clients")
    return {
        "tools": [t for t in tools if isinstance(t, str)] if isinstance(tools, list) else [],
        "clients": {k: v for k, v in clients.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(clients, dict) else {},
    }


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


def clamp_wait(query):
    """Re-emit only wait/timeout, as a duration the desk accepts, capped. Everything else in the query is dropped."""
    out = []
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
        allowed = set(cfg["tools"])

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
            with _lock:
                owner = _jobs.get(job)
            if owner != client:
                return self._deny(404, "not_found")
            if len(parts) == 2:
                return self._relay(*self._upstream("GET", "/jobs/" + job))
            if parts[2:] == ["wait"]:
                q = clamp_wait(query)
                return self._relay(*self._upstream("GET", "/jobs/%s/wait%s" % (job, "?" + q if q else "")))
            if parts[2] == "out" and len(parts) > 3:
                rel = "/".join(parts[3:])
                if not FILE_RE.match(rel) or ".." in rel.split("/") or rel.startswith("/"):
                    return self._deny(400, "bad_path")
                return self._relay(*self._upstream("GET", "/jobs/%s/out/%s" % (job, urllib.parse.quote(rel))))
        return self._deny(404, "not_found")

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
        q = clamp_wait(query)
        status, ctype, data = self._upstream("POST", "/tools/%s%s" % (name, "?" + q if q else ""), raw)
        if status in (200, 201, 202):
            try:
                job = json.loads(data).get("id")
            except (ValueError, AttributeError):
                job = None
            if isinstance(job, str) and JOB_RE.match(job):
                self._job = job
                with _lock:
                    _jobs[job] = client
                    while len(_jobs) > MAX_JOBS_TRACKED:
                        _jobs.popitem(last=False)
        return self._relay(status, ctype, data)

    def _relay(self, status, ctype, data):
        if len(data) > MAX_RESPONSE:
            return self._deny(502, "reply_too_large")
        self._send(status, data, ctype if ctype.startswith(("application/json", "text/plain")) else "application/octet-stream")


# -- admin commands -------------------------------------------------------------------------------------------
def cmd_add(path, name):
    if not NAME_RE.match(name):
        sys.exit("client name: letters, digits, _ and - only")
    cfg = load_config(path)
    if name in cfg["clients"]:
        sys.exit("client %s exists; revoke it first to reissue" % name)
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    cfg["clients"][name] = token_hash(token)
    save_config(path, cfg)
    print(token)
    print("(shown once; only its sha256 is stored)", file=sys.stderr)


def cmd_revoke(path, name):
    cfg = load_config(path)
    if cfg["clients"].pop(name, None) is None:
        sys.exit("no client %s" % name)
    save_config(path, cfg)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config", default=os.environ.get("DESK_REMOTE_CONFIG", DEFAULT_CONFIG))
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--listen", default="127.0.0.1:8081")
    s.add_argument("--desk", default="http://127.0.0.1:8080")
    sub.add_parser("add").add_argument("name")
    sub.add_parser("revoke").add_argument("name")
    sub.add_parser("list")
    a = ap.parse_args(argv)
    if a.cmd == "add":
        return cmd_add(a.config, a.name)
    if a.cmd == "revoke":
        return cmd_revoke(a.config, a.name)
    if a.cmd == "list":
        cfg = load_config(a.config)
        print("tools:", ", ".join(cfg["tools"]) or "(none: nothing is allowed)")
        print("clients:", ", ".join(sorted(cfg["clients"])) or "(none)")
        return
    host, _, port = a.listen.rpartition(":")
    if host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit("desk-remote listens on loopback only; the way in is the SSH tunnel")
    u = urllib.parse.urlsplit(a.desk)
    Handler.config_path = a.config
    Handler.desk = (u.hostname, u.port or 80)
    srv = ThreadingHTTPServer((host, int(port)), Handler)
    srv.daemon_threads = True
    log(level="info", msg="listening", listen=a.listen, desk=a.desk, config=a.config)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
