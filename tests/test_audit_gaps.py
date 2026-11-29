"""Missing tests from the once-over, tagged by category.

Run from the repo root:
    python3 -B -m unittest discover -s tests

Tests marked with "EXPOSES BUG:" fail against the current code and document the exact regression.
"""
import importlib.util
import io
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_module(name, rel_path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, rel_path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod                 # a dataclass looks its module up here
    spec.loader.exec_module(mod)
    return mod


# ============================================================================
# 1. Console: trailing-newline regex & lockdown extending pending deadline
# ============================================================================

class ConsoleAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.mkdtemp()
        os.environ.setdefault("SBXC_ETC", os.path.join(cls._tmp, "etc"))
        os.environ.setdefault("SBX_TOOLLIST", os.path.join(cls._tmp, "tools.list"))
        os.makedirs(os.environ["SBXC_ETC"], exist_ok=True)
        sys.path.insert(0, os.path.join(ROOT, "console"))
        import sbx_console as c
        cls.c = c

    # Category: Adversarial inputs and prompt injection
    # EXPOSES BUG: console/sbx_console.py memory_decide() and memory_retract() use .match() with $,
    # which matches a trailing "\n" and lets it reach URL construction instead of raising Bad (400).
    def test_memory_ids_with_trailing_newline_are_refused_as_bad(self):
        with mock.patch.object(self.c, "_loom", side_effect=AssertionError("should not call Loom")):
            with self.assertRaises(self.c.Bad):
                self.c.memory_decide("0123456789abcdef\n", "accept")
            with self.assertRaises(self.c.Bad):
                self.c.memory_retract("p-1\n")

    # Category: Tool idempotency and duplicate execution
    # EXPOSES BUG: console/sbx_console.py fw_lockdown() calls fw_apply() on a pending management change,
    # resetting _pending["deadline"] to now + REVERT_S on every call so repeated lockdowns prevent auto-revert.
    def test_repeated_lockdown_does_not_extend_pending_revert_deadline(self):
        c = self.c
        old_nft, old_etc, old_rev = c._nft, c.ETC, c.REVERT_S
        c.ETC = tempfile.mkdtemp()
        c.REVERT_S = 60
        c._nft = lambda args, stdin=None: (0, "table inet sbxfw {\n  chain forward {\n  }\n}" if args[0] == "list" else "")
        c._pending.update(timer=None, prev=None, text=None, deadline=0, policy=None, failed=False)
        try:
            base = c.validate_policy({"sbx_ifaces": ["eth1"]})
            c._save(c.render_ruleset(base)[0], base)
            c.fw_apply({"mgmt": [{"cidr": "10.0.0.0/8", "port": 22}]})
            orig_deadline = c._pending["deadline"]
            time.sleep(0.15)
            c.fw_lockdown()
            self.assertLessEqual(c._pending["deadline"], orig_deadline + 0.05,
                                 "fw_lockdown extended the unconfirmed change's revert deadline")
        finally:
            if c._pending["timer"]:
                c._pending["timer"].cancel()
            c._pending.update(timer=None, prev=None, text=None, deadline=0, policy=None, failed=False)
            c._nft, c.ETC, c.REVERT_S = old_nft, old_etc, old_rev


# ============================================================================
# 2. OutputRedactor: partial URL-encoding bypass
# ============================================================================

class RedactorAuditTests(unittest.TestCase):
    # Category: Adversarial inputs and prompt injection
    # EXPOSES BUG: harness/redact/output_redactor.py _URL_ENCODED_CANDIDATE only matches 3+ consecutive
    # %xx triples; encoding just the hyphens in a lowercase-hex OpenRouter key bypasses all 5 passes.
    def test_partially_url_encoded_openrouter_key_is_redacted(self):
        red_mod = _load_module("output_redactor_audit", "harness/redact/output_redactor.py")
        r = red_mod.OutputRedactor({"security": {"output_redaction": {"enabled": True}}})
        evaded = "sk%2Dor%2Dv1%2D" + "a1b2c3d4e5" * 6
        out = r.redact("leaked: " + evaded)
        self.assertTrue(out.redacted, "partially URL-encoded secret bypassed all redactor passes")
        self.assertNotIn("a1b2c3d4e5a1b2c3d4e5", out.text)


# ============================================================================
# 3. pi-bridge: deeply nested POST body & surviving FIFO child stderr EPIPE
# ============================================================================

class BridgeAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.path.join(ROOT, "harness", "bridge"))
        import pibridge as B
        import server as S
        cls.B, cls.S = B, S

    # Category: Adversarial inputs and prompt injection
    # EXPOSES BUG: harness/bridge/server.py H._body() does not catch RecursionError from json.loads,
    # returning 500 instead of 400.
    def test_deeply_nested_post_body_is_400_not_500(self):
        tmp = tempfile.mkdtemp()
        fake = [sys.executable, "-B", os.path.join(ROOT, "harness", "bridge", "tests", "fake_pi.py")]
        app = self.S.App(fake, state_dir=os.path.join(tmp, "st"), cwd_root=tmp)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), self.S.make_handler(app))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(app.reg.stop_all)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        payload = b'{"a":' * 5000 + b"1" + b"}" * 5000
        req = urllib.request.Request(base + "/sessions", data=payload, method="POST",
                                     headers={"Content-Type": "application/json"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(cm.exception.code, 400)

    # Category: Context eviction and state rehydration
    # EXPOSES BUG: harness/bridge/pibridge.py Session._spawn_fifo() uses stderr=subprocess.PIPE.
    # When the first bridge exits (detach_all), the pipe read end closes; the surviving Pi child
    # dies with BrokenPipeError/SIGPIPE the first time it logs to stderr after reattach.
    @unittest.skipUnless(hasattr(os, "mkfifo"), "POSIX FIFOs required")
    def test_reattached_fifo_session_survives_stderr_writes_after_bridge_restart(self):
        tmp = tempfile.mkdtemp()
        state = os.path.join(tmp, "state")
        ready = os.path.join(tmp, "ready.json")
        noisy_pi = os.path.join(tmp, "noisy_pi.py")
        with open(noisy_pi, "w") as f:
            f.write(
                "import json, sys\n"
                "for line in sys.stdin.buffer:\n"
                "    cmd = json.loads(line)\n"
                "    if cmd.get('type') == 'prompt':\n"
                "        sys.stderr.write('diagnostic after restart\\n')\n"
                "        sys.stderr.flush()\n"
                "    sys.stdout.write(json.dumps({'type': 'response', 'id': cmd.get('id'), 'success': True}) + '\\n')\n"
                "    sys.stdout.flush()\n"
            )
        cmd = [sys.executable, "-B", noisy_pi]
        script = (
            "import json, sys\n"
            "sys.path.insert(0, %r)\n"
            "import server as S\n"
            "app = S.App(%r, state_dir=%r, name='r', cwd_root=%r)\n"
            "s = app.reg.create(%r, 's')\n"
            "app.reg.detach_all()\n"
            "json.dump({'id': s.id, 'pid': s.pid}, open(%r, 'w'))\n"
        ) % (os.path.join(ROOT, "harness", "bridge"), cmd, state, tmp, tmp, ready)
        subprocess.run([sys.executable, "-B", "-c", script], check=True, timeout=15)
        with open(ready) as f:
            d = json.load(f)
        self.addCleanup(lambda: os.kill(d["pid"], signal.SIGKILL) if self.B._pid_alive(d["pid"]) else None)

        app = self.S.App(cmd, state_dir=state, name="r", cwd_root=tmp)
        self.addCleanup(app.reg.stop_all)
        s = app.reg.get(d["id"])
        self.assertEqual(s.info()["state"], "alive")
        resp = s.call({"type": "prompt", "message": "trigger stderr"}, timeout=5)
        self.assertTrue(resp["success"])
        # Still alive for a second command after writing to stderr
        self.assertTrue(s.call({"type": "get_state"}, timeout=5)["success"])


# ============================================================================
# 4. loomship: proxy bypass & deep-nesting poison pill
# ============================================================================

class LoomshipAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.path.join(ROOT, "harness", "loomship"))
        import loomship as LS
        cls.LS = LS

    def _start_loom(self):
        events = {}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                acks = []
                for e in body["events"]:
                    events[(e["session"], e["id"])] = e
                    acks.append({"session": e["session"], "id": e["id"], "seq": len(events), "hash": "h", "new": True})
                out = json.dumps({"acks": acks}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return "http://127.0.0.1:%d" % srv.server_address[1], events

    # Category: Adversarial inputs and prompt injection
    # EXPOSES BUG: harness/loomship/loomship.py Shipper._post() uses default urlopen(), which routes
    # loopback requests (and Authorization: Bearer ingest.token) through HTTP_PROXY if set.
    def test_loomship_ignores_http_proxy_for_loopback_loom(self):
        url, events = self._start_loom()
        d = tempfile.mkdtemp()
        sdir = os.path.join(d, "sessions", "--w--")
        os.makedirs(sdir)
        with open(os.path.join(sdir, "s.jsonl"), "w") as f:
            f.write(json.dumps({"type": "session", "id": "S1", "timestamp": "t0"}) + "\n")
        tok = os.path.join(d, "tok")
        open(tok, "w").write("tok-ingest\n")
        shipper = self.LS.Shipper(os.path.join(d, "sessions"), os.path.join(d, "st.json"), url, tok, timeout=5)
        with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
            ok = shipper.run_once()
        self.assertTrue(ok, "loomship routed loopback request through HTTP_PROXY")
        self.assertIn(("S1", "S1"), events)

    # Category: Non-termination and resource bounds
    # EXPOSES BUG: harness/loomship/loomship.py redact() uses 2 stack frames per dict level, so a ~600-deep
    # JSON line parses in C json.loads() but raises RecursionError in redact(), stalling the file forever.
    def test_moderately_nested_json_line_does_not_permanently_stall_file(self):
        url, events = self._start_loom()
        d = tempfile.mkdtemp()
        sdir = os.path.join(d, "sessions", "--w--")
        os.makedirs(sdir)
        path = os.path.join(sdir, "s.jsonl")
        deep = b'{"type":"message","id":"deep","d":' + b'{"a":' * 600 + b'"x"' + b'}' * 600 + b"}\n"
        tail = json.dumps({"type": "message", "id": "after", "message": {"role": "user", "content": "ok"}}).encode() + b"\n"
        with open(path, "wb") as f:
            f.write(json.dumps({"type": "session", "id": "S1", "timestamp": "t0"}).encode() + b"\n")
            f.write(deep)
            f.write(tail)
        tok = os.path.join(d, "tok")
        open(tok, "w").write("tok-ingest\n")
        shipper = self.LS.Shipper(os.path.join(d, "sessions"), os.path.join(d, "st.json"), url, tok, timeout=5)
        ok = shipper.run_once()
        self.assertTrue(ok)
        self.assertIn(("S1", "after"), events)


# ============================================================================
# 5. proposer: non-termination, accepted-proposal dedup, trailing-brace JSON
# ============================================================================

class ProposerAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.path.join(ROOT, "harness", "proposer"))
        import propose as P
        cls.P = P

    # Category: Non-termination and resource bounds
    # EXPOSES BUG: harness/proposer/propose.py window_of() loops forever if Loom returns a page
    # whose last seq does not advance past cur.
    def test_window_of_terminates_if_loom_returns_non_advancing_seq(self):
        calls = 0

        def stuck_http(url, *a, **k):
            nonlocal calls
            calls += 1
            if calls > 10:
                raise AssertionError("window_of() looped without advancing seq")
            return {"events": [{"seq": 5, "trust": "trusted", "role": "user", "text": "hi"}]}

        with mock.patch.object(self.P, "_http", stuck_http):
            try:
                self.P.window_of("S1", 0)
            except self.P.Fail:
                pass
        self.assertLessEqual(calls, 3)

    # Category: Output truncation and schema edge cases
    # EXPOSES BUG: harness/proposer/propose.py parse() uses s[s.find("{"):s.rfind("}") + 1],
    # which fails when the model adds prose containing braces after the JSON object.
    def test_parse_handles_braces_in_trailing_prose(self):
        content = '{"memories": [{"text": "Core is ai.", "events": [2]}]}\nNote: {checked}'
        out = self.P.parse(content, {2})
        self.assertEqual([x["text"] for x in out], ["Core is ai."])

    # Category: Memory lifecycle (recall, expiration, and refusal)
    # EXPOSES BUG: harness/proposer/propose.py Proposer.run_once() only fetches active memories and
    # pending proposals; an already-accepted proposal (waiting for memq pop) is re-proposed.
    def test_already_accepted_proposal_is_not_reproposed(self):
        pushed = []

        def fake_http(url, body=None, headers=None):
            if "/memories?" in url:
                return {"memories": []}
            if "/proposals?status=pending" in url:
                return {"proposals": []}
            if "/proposals?status=accepted" in url:
                return {"proposals": [{"text": "Core is ai."}]}
            if "/events/sessions" in url:
                return {"sessions": [{"session": "S1", "last_seq": 2, "last_ts": "2026-11-24T10:00:00Z", "forgotten": 0}]}
            if "/events?" in url:
                if "after=0" in url:
                    return {"events": [{"seq": 2, "role": "user", "trust": "trusted", "text": "core is ai"}]}
                return {"events": []}
            if "/chat/completions" in url:
                return {"choices": [{"message": {"content": json.dumps({"memories": [{"text": "Core is ai.", "events": [2]}]})}}]}
            if url.endswith("/proposals"):
                pushed.append(body)
                return {"id": "p1", "status": "pending"}
            raise AssertionError(url)

        d = tempfile.mkdtemp()
        tok = os.path.join(d, "tok")
        open(tok, "w").write("t")
        with mock.patch.object(self.P, "_http", fake_http), mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "k"}):
            self.P.Proposer(os.path.join(d, "st.json"), tok, 30).run_once()
        self.assertEqual(pushed, [], "already-accepted proposal was queued a second time")


# ============================================================================
# 6. fanout & memq: empty stubs, Infinity/bool params, limit bounds
# ============================================================================

class DeskToolsAuditTests(unittest.TestCase):
    # Category: Tool idempotency and duplicate execution / Output truncation and schema edge cases
    # EXPOSES BUG: desk-tools/fanout/run.py treats stubs:[] as falsy and calls 8 DEFAULT_STUBS,
    # accepts temperature:Infinity, and coerces bool timeout_s/max_tokens via int(True).
    def test_fanout_rejects_empty_stubs_bool_numbers_and_infinite_temperature(self):
        seen = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                seen.append(self.rfile.read(int(self.headers["Content-Length"])))
                out = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        tmp = tempfile.mkdtemp()
        keys = os.path.join(tmp, "keys.json")
        with open(keys, "w") as f:
            json.dump({"openrouter": {"base_url": f"http://127.0.0.1:{srv.server_port}/v1", "headers": {}}}, f)
        run_py = os.path.join(ROOT, "desk-tools", "fanout", "run.py")
        env = dict(os.environ, FANOUT_KEYS=keys)

        for label, req in [
            ("empty stubs", {"prompt": "q", "stubs": [], "synthesizer": {"backend": "none"}}),
            ("infinite temperature", {"prompt": "q", "temperature": float("inf"),
                                      "stubs": [{"name": "a", "model": "m/a"}], "synthesizer": {"backend": "none"}}),
            ("bool timeout_s", {"prompt": "q", "timeout_s": True,
                                "stubs": [{"name": "a", "model": "m/a"}], "synthesizer": {"backend": "none"}}),
        ]:
            with self.subTest(label):
                seen.clear()
                p = subprocess.run([sys.executable, "-B", run_py], input=json.dumps(req),
                                   capture_output=True, text=True, env=env, timeout=15)
                self.assertEqual(p.returncode, 1, p.stdout)
                self.assertEqual(seen, [], f"{label} still made an outbound API call")

    # Category: Output truncation and schema edge cases
    # EXPOSES BUG: desk-tools/memq/run.py does not bound search limit (allows -1, True, 100 > tcs maxItems 50).
    def test_memq_search_rejects_out_of_range_and_bool_limit(self):
        M = _load_module("memq_audit", "desk-tools/memq/run.py")
        for bad_limit in (-1, True, 51):
            with self.subTest(limit=bad_limit):
                out = io.StringIO()
                with mock.patch.object(M, "call", side_effect=AssertionError("should reject before calling Loom")), \
                        mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"op": "search", "query": "x", "limit": bad_limit}))), \
                        redirect_stdout(out):
                    self.assertEqual(M.desk(), 0)
                doc = json.loads(out.getvalue())
                self.assertIs(doc["ok"], False)


if __name__ == "__main__":
    unittest.main()
