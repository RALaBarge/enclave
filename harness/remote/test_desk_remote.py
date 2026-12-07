#!/usr/bin/env python3
"""Tests for desk-remote against a stand-in desk. Run:  python3 -B -m unittest discover -s harness/remote"""
import http.client
import io
import json
import os
import contextlib
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import desk_remote as dr


class FakeDesk(BaseHTTPRequestHandler):
    seen = []
    metas = {}     # job id -> meta the desk stored with it

    def log_message(self, *a):
        pass

    def _send(self, status, doc, raw=None):
        data = raw if raw is not None else json.dumps(doc).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        FakeDesk.seen.append(("GET", self.path))
        if self.path == "/tools":
            return self._send(200, [{"name": "read"}, {"name": "bash"}, {"name": "memq"}])
        if self.path in ("/tools/read", "/tools/bash", "/tools/memq"):
            return self._send(200, {"name": self.path.split("/")[-1], "summary": "Read a file.",
                                    "input": {"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}},
                                    "output": {"schema": {"type": "object", "properties": {"content": {"type": "string"}}}},
                                    "integrity": {"run_sha256": "deadbeef"}, "sandbox": {"bind": [{"src": "/run/x", "dst": "/y"}]},
                                    "execution": {"timeout_ms": 680000}})
        if self.path.startswith("/jobs/job-1") or self.path.startswith("/jobs/job-2"):
            job = self.path.split("/")[2]
            return self._send(200, {"id": job, "status": "done", "meta": FakeDesk.metas.get(job, {})})
        if self.path == "/jobs/pi-job":
            return self._send(200, {"id": "pi-job", "status": "done", "result": "pi's data"})
        self._send(404, {"error": "no"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        FakeDesk.seen.append(("POST", self.path, body))
        job = "job-1" if self.path.startswith("/tools/read") else "job-2"
        FakeDesk.metas[job] = json.loads(body).get("meta", {})
        self._send(200, {"id": job, "status": "done", "result": {"ok": True}})


def serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    return srv


class Base(unittest.TestCase):
    def setUp(self):
        FakeDesk.seen.clear()
        FakeDesk.metas.clear()
        dr._jobs.clear()
        dr._openapi_cache.clear()
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = os.path.join(self.tmp.name, "remote.json")
        self.set_tools(["read", "bash"])
        self.desk = serve(FakeDesk)
        self.as_peer = "127.0.0.1"
        H = type("H", (dr.Handler,), {"config_path": self.cfg, "desk": ("127.0.0.1", self.desk.server_port)})
        self.proxy = serve(H)
        self._stdout = contextlib.redirect_stdout(io.StringIO())
        self.logbuf = self._stdout.__enter__()

    def set_tools(self, tools):
        with open(self.cfg, "w") as f:
            json.dump({"tools": tools}, f)

    def tearDown(self):
        self._stdout.__exit__(None, None, None)
        for srv in (self.proxy, self.desk):
            srv.shutdown()
            srv.server_close()
        self.tmp.cleanup()

    def req(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=5)
        h = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        raw = r.read()
        c.close()
        try:
            return r.status, json.loads(raw)
        except ValueError:
            return r.status, raw


class Peers(Base):
    def test_only_tailnet_and_loopback_peers_are_accepted(self):
        for ok in ("100.64.0.1", "100.95.249.61", "100.127.255.254", "127.0.0.1"):
            self.assertTrue(dr.tailnet_peer(ok), ok)
        for bad in ("192.168.1.50", "10.77.0.2", "100.63.255.255", "100.128.0.1", "8.8.8.8", "not-an-ip", ""):
            self.assertFalse(dr.tailnet_peer(bad), bad)

    def test_a_non_tailnet_peer_gets_403_and_never_reaches_the_desk(self):
        lan = proxy_as(self, "192.168.1.50")
        self.assertEqual(call(lan, "GET", "/tools")[0], 403)
        self.assertEqual(call(lan, "POST", "/tools/read", {"input": {}})[0], 403)
        self.assertEqual(call(proxy_as(self, "100.64.0.7"), "GET", "/tools")[0], 200)
        self.assertEqual([x for x in FakeDesk.seen if x[1].startswith("/tools/read")], [])


class Listen(unittest.TestCase):
    def test_listen_resolves_addresses_and_rejects_nonsense(self):
        self.assertEqual(dr.listen_address("127.0.0.1:8081"), ("127.0.0.1", 8081))
        self.assertEqual(dr.listen_address("lo:9"), ("127.0.0.1", 9))
        for bad in ("8081", "tailscale0", "nosuchif0:80"):
            with self.assertRaises(SystemExit):
                dr.listen_address(bad)

    def test_serve_refuses_a_lan_or_wildcard_address(self):
        for spec in ("0.0.0.0:8081", "192.168.1.152:8081"):
            with self.assertRaises(SystemExit):
                with contextlib.redirect_stderr(io.StringIO()):
                    dr.main(["--listen", spec])


def proxy_as(test, peer):
    """A second proxy in front of the same stand-in desk whose callers appear to come from `peer`."""
    class As(dr.Handler):
        config_path = test.cfg
        desk = ("127.0.0.1", test.desk.server_port)

        def setup(self):
            super().setup()
            self.client_address = (peer, 1)
    srv = serve(As)
    test.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
    return srv


def call(srv, method, path, body=None):
    c = http.client.HTTPConnection("127.0.0.1", srv.server_port, timeout=5)
    c.request(method, path, body=json.dumps(body).encode() if body is not None else None,
              headers={"Content-Type": "application/json"} if body is not None else {})
    r = c.getresponse()
    raw = r.read()
    c.close()
    return r.status, json.loads(raw)


class Tools(Base):
    def test_list_is_filtered_to_the_allowlist(self):
        s, doc = self.req("GET", "/tools")
        self.assertEqual(s, 200)
        self.assertEqual(sorted(t["name"] for t in doc), ["bash", "read"])

    def test_a_tool_off_the_list_is_404_and_never_reaches_the_desk(self):
        self.assertEqual(self.req("GET", "/tools/memq")[0], 404)
        self.assertEqual(self.req("POST", "/tools/memq", {"input": {}})[0], 404)
        self.assertEqual(FakeDesk.seen, [])

    def test_empty_missing_or_broken_config_allows_nothing_and_edits_apply_at_once(self):
        self.set_tools([])
        self.assertEqual(self.req("GET", "/tools")[1], [])
        self.assertEqual(self.req("POST", "/tools/read", {"input": {}})[0], 404)
        os.unlink(self.cfg)
        self.assertEqual(self.req("GET", "/tools")[1], [])
        with open(self.cfg, "w") as f:
            f.write("{not json")
        self.assertEqual(self.req("GET", "/tools")[1], [])
        self.set_tools(["read"])
        self.assertEqual([t["name"] for t in self.req("GET", "/tools")[1]], ["read"])

    def test_submit_passes_the_body_through_stamps_the_caller_and_clamps_wait(self):
        s, doc = self.req("POST", "/tools/read?wait=9999s&evil=1", {"input": {"path": "a"}})
        self.assertEqual((s, doc["id"]), (200, "job-1"))
        method, path, body = FakeDesk.seen[-1]
        self.assertEqual(path, "/tools/read?wait=55s")
        self.assertEqual(json.loads(body), {"input": {"path": "a"}, "meta": {"remote_client": "127.0.0.1"}})
        self.req("POST", "/tools/read", {"input": {}})
        self.assertEqual(FakeDesk.seen[-1][1], "/tools/read?wait=50s")      # no ?wait= holds the call by default
        self.req("POST", "/tools/read?wait=0", {"input": {}})
        self.assertEqual(FakeDesk.seen[-1][1], "/tools/read?wait=0s")

    def test_a_caller_cannot_choose_its_own_owner_or_borrow_anothers_idempotency_key(self):
        self.req("POST", "/tools/read", {"input": {}, "meta": {"remote_client": "100.64.0.9", "why": "x"}, "idempotency_key": "k1"})
        sent = json.loads(FakeDesk.seen[-1][2])
        self.assertEqual(sent["meta"], {"remote_client": "127.0.0.1", "why": "x"})
        self.assertEqual(sent["idempotency_key"], "127.0.0.1:k1")

    def test_bad_names_and_bodies(self):
        self.assertEqual(self.req("GET", "/tools/..%2fjobs")[0], 400)
        self.assertEqual(self.req("POST", "/tools/read", [1])[0], 400)
        self.assertEqual(FakeDesk.seen, [])

    def test_oversize_body_is_refused(self):
        # The proxy answers before reading the body, so the client may see 413 or lose the connection mid-send.
        try:
            s, _ = self.req("POST", "/tools/read", {"input": "x" * (dr.MAX_REQUEST + 10)})
            self.assertEqual(s, 413)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.assertEqual(FakeDesk.seen, [])


class OpenAPI(Base):
    def test_the_spec_covers_the_allowed_tools_and_uses_the_contract_schemas(self):
        s, spec = self.req("GET", "/openapi.json")
        self.assertEqual(s, 200)
        self.assertEqual(spec["openapi"], "3.0.3")
        self.assertNotIn("security", spec)
        self.assertEqual(sorted(p for p in spec["paths"] if p.startswith("/tools/")), ["/tools/bash", "/tools/read"])
        self.assertIn("/jobs/{id}/wait", spec["paths"])
        op = spec["paths"]["/tools/read"]["post"]
        body = op["requestBody"]["content"]["application/json"]["schema"]
        self.assertEqual(body["required"], ["input"])
        self.assertEqual(body["properties"]["input"]["required"], ["path"])
        done = op["responses"]["200"]["content"]["application/json"]["schema"]
        self.assertEqual(done["properties"]["result"]["properties"]["content"], {"type": "string"})
        self.assertIn("Read a file.", op["description"])

    def test_contract_internals_do_not_reach_the_spec(self):
        text = json.dumps(self.req("GET", "/openapi.json")[1])
        for leak in ("deadbeef", "/run/x", "680000", "run_sha256"):
            self.assertNotIn(leak, text)


class Jobs(Base):
    def test_a_caller_reads_its_own_job_even_after_a_restart(self):
        self.req("POST", "/tools/read", {"input": {}})
        dr._jobs.clear()                       # what a restart does to the cache
        self.assertEqual(self.req("GET", "/jobs/job-1")[0], 200)
        self.assertEqual(self.req("GET", "/jobs/job-1/wait?timeout=3")[0], 200)
        self.assertEqual(FakeDesk.seen[-1][1], "/jobs/job-1/wait?timeout=3s")

    def test_another_machine_and_pis_jobs_are_404(self):
        self.req("POST", "/tools/read", {"input": {}})
        other = proxy_as(self, "100.64.0.2")
        self.assertEqual(call(other, "GET", "/jobs/job-1")[0], 404)
        self.assertEqual(self.req("GET", "/jobs/pi-job")[0], 404)
        FakeDesk.metas["job-9"] = {}           # a job with no owner, such as Pi's
        self.assertEqual(self.req("GET", "/jobs/job-9")[0], 404)

    def test_out_files_reject_traversal(self):
        self.req("POST", "/tools/read", {"input": {}})
        self.assertEqual(self.req("GET", "/jobs/job-1/out/../../etc/passwd")[0], 400)
        self.assertEqual(self.req("GET", "/jobs/job-1/out/a%2f..%2fb")[0], 400)
        self.assertEqual(self.req("GET", "/jobs/job-1/out/result.txt")[0], 200)


class Routes(Base):
    def test_every_other_route_and_method_is_refused(self):
        for m, p in (("GET", "/jobs"), ("GET", "/queue"), ("GET", "/"), ("GET", "/preflight"), ("POST", "/batches"),
                     ("DELETE", "/jobs/job-1"), ("POST", "/jobs/job-1/ack"), ("GET", "/jobs/wait-any"),
                     ("PUT", "/tools/read"), ("DELETE", "/tools/read")):
            s, _ = self.req(m, p, {} if m in ("POST", "PUT") else None)
            self.assertIn(s, (404, 405), (m, p))
        self.assertEqual(FakeDesk.seen, [])

    def test_a_post_that_is_not_json_is_refused(self):
        # text/plain is what a web page can send cross-origin with no preflight
        c = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=5)
        c.request("POST", "/tools/read", body=b'{"input":{}}', headers={"Content-Type": "text/plain"})
        r = c.getresponse()
        r.read()
        c.close()
        self.assertEqual(r.status, 415)
        self.assertEqual(FakeDesk.seen, [])

    def test_the_desk_down_is_a_502_not_a_traceback(self):
        self.desk.shutdown()
        self.desk.server_close()
        self.desk.shutdown = lambda: None
        self.desk.server_close = lambda: None
        s, doc = self.req("GET", "/tools/read")
        self.assertEqual((s, doc), (502, {"error": "desk_unreachable"}))


class Audit(Base):
    def test_one_line_per_request_naming_the_caller_without_bodies(self):
        self.req("POST", "/tools/read", {"input": {"secret": "hunter2"}})
        lines = [json.loads(l) for l in self.logbuf.getvalue().splitlines()]
        self.assertEqual(len(lines), 1)
        self.assertEqual((lines[0]["client"], lines[0]["tool"], lines[0]["job"], lines[0]["status"]),
                         ("127.0.0.1", "read", "job-1", 200))
        self.assertNotIn("hunter2", self.logbuf.getvalue())


class Deployment(unittest.TestCase):
    ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

    def read(self, *p):
        with open(os.path.join(self.ROOT, *p), encoding="utf-8") as f:
            return f.read()

    def test_the_unit_is_unprivileged_listens_on_the_tailnet_and_is_not_enabled_by_provisioning(self):
        unit = self.read("harness", "systemd", "desk-remote.service")
        self.assertIn("--listen tailscale0:8081", unit)
        self.assertIn("User=deskremote", unit)
        self.assertIn("tailscaled.service", unit)
        self.assertNotIn("AF_NETLINK", unit)
        self.assertNotRegex(self.read("image", "provision.sh"), r"enable[^\n]*desk-remote")


if __name__ == "__main__":
    unittest.main()
