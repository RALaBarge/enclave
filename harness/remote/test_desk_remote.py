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
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = os.path.join(self.tmp.name, "remote.json")
        self.tok = {}
        for n in ("alice", "bob"):
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                dr.cmd_add(self.cfg, n)
            self.tok[n] = out.getvalue().strip()
        doc = dr.load_config(self.cfg)
        doc["tools"] = ["read", "bash"]
        dr.save_config(self.cfg, doc)
        self.desk = serve(FakeDesk)
        H = type("H", (dr.Handler,), {"config_path": self.cfg, "desk": ("127.0.0.1", self.desk.server_port)})
        self.proxy = serve(H)
        self._stdout = contextlib.redirect_stdout(io.StringIO())
        self.logbuf = self._stdout.__enter__()

    def tearDown(self):
        self._stdout.__exit__(None, None, None)
        for srv in (self.proxy, self.desk):
            srv.shutdown()
            srv.server_close()
        self.tmp.cleanup()

    def req(self, method, path, body=None, who="alice", token=None):
        c = http.client.HTTPConnection("127.0.0.1", self.proxy.server_port, timeout=5)
        h = {}
        t = token if token is not None else self.tok.get(who)
        if t:
            h["Authorization"] = "Bearer " + t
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


class Auth(Base):
    def test_no_token_wrong_token_and_wrong_scheme_are_401(self):
        self.assertEqual(self.req("GET", "/tools", who=None)[0], 401)
        self.assertEqual(self.req("GET", "/tools", token="dr_nope")[0], 401)
        self.assertEqual(self.req("GET", "/tools", token="")[0], 401)
        self.assertEqual(FakeDesk.seen, [])

    def test_revoke_takes_effect_without_a_restart(self):
        self.assertEqual(self.req("GET", "/tools")[0], 200)
        dr.cmd_revoke(self.cfg, "alice")
        self.assertEqual(self.req("GET", "/tools")[0], 401)
        self.assertEqual(self.req("GET", "/tools", who="bob")[0], 200)

    def test_only_the_hash_is_stored(self):
        with open(self.cfg) as f:
            text = f.read()
        self.assertNotIn(self.tok["alice"], text)
        self.assertIn(dr.token_hash(self.tok["alice"]), text)

    def test_missing_config_allows_nothing(self):
        os.unlink(self.cfg)
        self.assertEqual(self.req("GET", "/tools")[0], 401)


class Tools(Base):
    def test_list_is_filtered_to_the_allowlist(self):
        s, doc = self.req("GET", "/tools")
        self.assertEqual(s, 200)
        self.assertEqual(sorted(t["name"] for t in doc), ["bash", "read"])

    def test_a_tool_off_the_list_is_404_and_never_reaches_the_desk(self):
        self.assertEqual(self.req("GET", "/tools/memq")[0], 404)
        self.assertEqual(self.req("POST", "/tools/memq", {"input": {}})[0], 404)
        self.assertEqual(FakeDesk.seen, [])

    def test_empty_allowlist_allows_nothing(self):
        doc = dr.load_config(self.cfg)
        doc["tools"] = []
        dr.save_config(self.cfg, doc)
        self.assertEqual(self.req("GET", "/tools")[1], [])
        self.assertEqual(self.req("POST", "/tools/read", {"input": {}})[0], 404)

    def test_submit_passes_the_body_through_and_clamps_wait(self):
        s, doc = self.req("POST", "/tools/read?wait=9999s&evil=1", {"input": {"path": "a"}})
        self.assertEqual((s, doc["id"]), (200, "job-1"))
        method, path, body = FakeDesk.seen[-1]
        self.assertEqual(path, "/tools/read?wait=55s")
        self.req("POST", "/tools/read", {"input": {}})
        self.assertEqual(FakeDesk.seen[-1][1], "/tools/read?wait=50s")      # no ?wait= holds the call by default
        self.req("POST", "/tools/read?wait=0", {"input": {}})
        self.assertEqual(FakeDesk.seen[-1][1], "/tools/read?wait=0s")
        self.assertEqual(json.loads(body), {"input": {"path": "a"}, "meta": {"remote_client": "alice"}})

    def test_a_caller_cannot_choose_its_own_owner_or_borrow_anothers_idempotency_key(self):
        self.req("POST", "/tools/read", {"input": {}, "meta": {"remote_client": "bob", "why": "x"}, "idempotency_key": "k1"})
        sent = json.loads(FakeDesk.seen[-1][2])
        self.assertEqual(sent["meta"], {"remote_client": "alice", "why": "x"})
        self.assertEqual(sent["idempotency_key"], "alice:k1")

    def test_per_client_tools_narrow_the_ceiling(self):
        doc = dr.load_config(self.cfg)
        doc["client_tools"] = {"alice": ["read"], "bob": ["read", "memq"]}     # memq is above the ceiling: no effect
        dr.save_config(self.cfg, doc)
        self.assertEqual([t["name"] for t in self.req("GET", "/tools")[1]], ["read"])
        self.assertEqual(self.req("POST", "/tools/bash", {"input": {}})[0], 404)
        self.assertEqual(sorted(t["name"] for t in self.req("GET", "/tools", who="bob")[1]), ["read"])
        doc["client_tools"] = {"alice": []}
        dr.save_config(self.cfg, doc)
        self.assertEqual(self.req("GET", "/tools")[1], [])
        self.assertEqual(len(self.req("GET", "/tools", who="bob")[1]), 2)    # not narrowed: the whole ceiling

    def test_add_with_tools_and_revoke_drops_them(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            dr.cmd_add(self.cfg, "carol", ["read", "read"])
        self.assertEqual(dr.load_config(self.cfg)["client_tools"]["carol"], ["read"])
        dr.cmd_revoke(self.cfg, "carol")
        self.assertNotIn("carol", dr.load_config(self.cfg)["client_tools"])

    def test_bad_names_and_bodies(self):
        self.assertEqual(self.req("GET", "/tools/..%2fjobs")[0], 400)
        self.assertEqual(self.req("POST", "/tools/read", [1])[0], 400)
        self.assertEqual(FakeDesk.seen, [])

    def test_oversize_body_is_refused(self):
        s, _ = self.req("POST", "/tools/read", {"input": "x" * (dr.MAX_REQUEST + 10)})
        self.assertEqual(s, 413)


class OpenAPI(Base):
    def setUp(self):
        super().setUp()
        dr._openapi_cache.clear()

    def test_the_spec_covers_exactly_the_clients_tools_and_uses_the_contract_schemas(self):
        s, spec = self.req("GET", "/openapi.json")
        self.assertEqual(s, 200)
        self.assertEqual(spec["openapi"], "3.0.3")
        self.assertEqual(sorted(p for p in spec["paths"] if p.startswith("/tools/")), ["/tools/bash", "/tools/read"])
        self.assertIn("/jobs/{id}/wait", spec["paths"])
        op = spec["paths"]["/tools/read"]["post"]
        body = op["requestBody"]["content"]["application/json"]["schema"]
        self.assertEqual(body["required"], ["input"])
        self.assertEqual(body["properties"]["input"]["required"], ["path"])
        done = op["responses"]["200"]["content"]["application/json"]["schema"]
        self.assertEqual(done["properties"]["result"]["properties"]["content"], {"type": "string"})
        self.assertEqual(spec["security"], [{"bearer": []}])
        self.assertIn("Read a file.", op["description"])

    def test_contract_internals_do_not_reach_the_spec(self):
        text = json.dumps(self.req("GET", "/openapi.json")[1])
        for leak in ("deadbeef", "/run/x", "680000", "run_sha256"):
            self.assertNotIn(leak, text)

    def test_the_spec_follows_the_clients_own_tool_list(self):
        doc = dr.load_config(self.cfg)
        doc["client_tools"] = {"alice": ["read"]}
        dr.save_config(self.cfg, doc)
        spec = self.req("GET", "/openapi.json")[1]
        self.assertEqual([p for p in spec["paths"] if p.startswith("/tools/")], ["/tools/read"])

    def test_the_spec_needs_a_token(self):
        self.assertEqual(self.req("GET", "/openapi.json", who=None)[0], 401)


class Jobs(Base):
    def test_a_client_reads_its_own_job(self):
        self.req("POST", "/tools/read", {"input": {}})
        self.assertEqual(self.req("GET", "/jobs/job-1")[0], 200)
        self.assertEqual(self.req("GET", "/jobs/job-1/wait?timeout=3")[0], 200)
        self.assertEqual(FakeDesk.seen[-1][1], "/jobs/job-1/wait?timeout=3s")

    def test_ownership_survives_a_proxy_restart(self):
        self.req("POST", "/tools/read", {"input": {}})
        dr._jobs.clear()                       # what a restart does to the cache
        self.assertEqual(self.req("GET", "/jobs/job-1")[0], 200)
        dr._jobs.clear()
        self.assertEqual(self.req("GET", "/jobs/job-1", who="bob")[0], 404)

    def test_another_client_and_pis_jobs_are_404(self):
        self.req("POST", "/tools/read", {"input": {}})
        self.assertEqual(self.req("GET", "/jobs/job-1", who="bob")[0], 404)
        self.assertEqual(self.req("GET", "/jobs/pi-job")[0], 404)
        # a refused read asks the desk who owns the job and relays nothing of it
        self.assertEqual(self.req("GET", "/jobs/pi-job/out/x.txt")[0], 404)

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

    def test_the_desk_down_is_a_502_not_a_traceback(self):
        self.desk.shutdown()
        self.desk.server_close()
        self.desk.shutdown = lambda: None
        self.desk.server_close = lambda: None
        s, doc = self.req("GET", "/tools/read")
        self.assertEqual((s, doc), (502, {"error": "desk_unreachable"}))


class Audit(Base):
    def test_one_line_per_request_without_bodies_or_tokens(self):
        self.req("POST", "/tools/read", {"input": {"secret": "hunter2"}})
        self.req("GET", "/tools", who=None)
        lines = [json.loads(l) for l in self.logbuf.getvalue().splitlines()]
        self.assertEqual(len(lines), 2)
        first = lines[0]
        self.assertEqual((first["client"], first["tool"], first["job"], first["status"]), ("alice", "read", "job-1", 200))
        self.assertIsNone(lines[1]["client"])
        text = self.logbuf.getvalue()
        self.assertNotIn("hunter2", text)
        self.assertNotIn(self.tok["alice"], text)


class OpenListener(Base):
    def setUp(self):
        super().setUp()
        H = type("O", (dr.Handler,), {"config_path": self.cfg, "desk": ("127.0.0.1", self.desk.server_port), "open_port": True})
        self.open = serve(H)

    def tearDown(self):
        self.open.shutdown()
        self.open.server_close()
        super().tearDown()

    def hit(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.open.server_port, timeout=5)
        c.request(method, path, body=json.dumps(body).encode() if body is not None else None,
                  headers={"Content-Type": "application/json"} if body is not None else {})
        r = c.getresponse()
        raw = r.read()
        c.close()
        return r.status, json.loads(raw)

    def test_closed_by_default(self):
        self.assertEqual(self.hit("GET", "/tools")[0], 401)
        self.assertEqual(FakeDesk.seen, [])

    def test_open_serves_the_named_client_with_no_token_and_the_same_limits(self):
        dr.cmd_open(self.cfg, "tunnel", ["read"])
        s, doc = self.hit("GET", "/tools")
        self.assertEqual((s, [t["name"] for t in doc]), (200, ["read"]))
        self.assertEqual(self.hit("POST", "/tools/bash", {"input": {}})[0], 404)
        self.assertEqual(self.hit("POST", "/tools/read", {"input": {}})[0], 200)
        self.assertEqual(json.loads(FakeDesk.seen[-1][2])["meta"], {"remote_client": "tunnel"})
        self.assertEqual(self.hit("GET", "/jobs/job-1")[0], 200)
        self.assertEqual(self.req("GET", "/jobs/job-1", who="bob")[0], 404)       # a token client still cannot read it
        self.assertEqual(self.hit("GET", "/jobs")[0], 404)

    def test_close_and_the_log_names_the_client(self):
        dr.cmd_open(self.cfg, "tunnel")
        self.assertEqual(self.hit("GET", "/tools")[0], 200)
        dr.cmd_close(self.cfg)
        self.assertEqual(self.hit("GET", "/tools")[0], 401)
        self.assertIn('"client":"tunnel"', self.logbuf.getvalue())

    def test_the_token_port_ignores_open_client(self):
        dr.cmd_open(self.cfg, "tunnel")
        self.assertEqual(self.req("GET", "/tools", who=None)[0], 401)

    def test_open_refuses_a_name_that_is_a_token_client(self):
        with self.assertRaises(SystemExit):
            dr.cmd_open(self.cfg, "alice")


class Deployment(unittest.TestCase):
    ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

    def read(self, *p):
        with open(os.path.join(self.ROOT, *p), encoding="utf-8") as f:
            return f.read()

    def test_sshd_lets_sbxremote_forward_to_8081_only(self):
        text = self.read("image", "setup-core.sh")
        block = text.split("Match User sbxremote", 1)[1].split("EOF", 1)[0]
        self.assertIn("PermitOpen 127.0.0.1:8081 127.0.0.1:8082\n", block)
        self.assertIn("ForceCommand /usr/sbin/nologin", block)
        self.assertNotIn("PermitTTY yes", block)

    def test_the_unit_is_unprivileged_loopback_and_not_enabled_by_provisioning(self):
        unit = self.read("harness", "systemd", "desk-remote.service")
        self.assertIn("--listen 127.0.0.1:8081", unit)
        self.assertIn("--open-listen 127.0.0.1:8082", unit)
        self.assertIn("User=deskremote", unit)
        self.assertNotIn("AF_NETLINK", unit)
        self.assertNotRegex(self.read("image", "provision.sh"), r"enable[^\n]*desk-remote")

    def test_serve_refuses_a_non_loopback_listen(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                dr.main(["serve", "--listen", "0.0.0.0:8081"])


if __name__ == "__main__":
    unittest.main()
