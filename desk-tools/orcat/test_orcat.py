"""Tests for orcat, against a fake OpenRouter on loopback. No network, no real keys.

  python3 -B -m unittest discover -s desk-tools/orcat
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
RUN = os.path.join(HERE, "run.py")

MODELS = {"data": [
    {"id": "a/cheap", "name": "Cheap", "created": 10, "context_length": 8000,
     "pricing": {"prompt": "0.000001", "completion": "0.000002"},
     "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}},
    {"id": "b/big", "name": "Big Vision", "created": 30, "context_length": 1000000,
     "pricing": {"prompt": "0.00001", "completion": "0.00003"},
     "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
     "description": "d" * 5000},
    {"id": "c/free", "name": "Free", "created": 20, "context_length": 32000,
     "pricing": {"prompt": "0", "completion": "0"}, "architecture": {"input_modalities": ["text"]}},
    {"id": "d/unpriced", "name": "Odd", "context_length": 4000},
    {"id": "e/router", "name": "Router", "context_length": 9000, "pricing": {"prompt": "-1", "completion": "-1"}},
]}


class Fake(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        Fake.seen.append((self.path, dict(self.headers)))
        path = self.path.split("?")[0]
        if path == "/api/v1/models":
            doc = MODELS
        elif path == "/api/v1/models/a/cheap/endpoints":
            doc = {"data": {"endpoints": [{"provider_name": "P1", "quantization": "fp8", "context_length": 8000,
                                           "pricing": {"prompt": "0.000001"}, "uptime_last_30m": 99.5, "secret": "no"}]}}
        elif path == "/api/v1/models/f/many/endpoints":
            deep = cur = {}
            for _ in range(5000):
                cur["x"] = {}
                cur = cur["x"]
            doc = {"data": {"endpoints": [{"provider_name": "P%d" % i, "pricing": deep} for i in range(150)]}}
        elif path == "/api/v1/providers":
            doc = {"data": [{"name": "P1", "slug": "p1", "privacy_policy_url": "https://p1/priv"}]}
        elif path == "/api/v1/credits":
            doc = {"data": {"total_credits": 10, "total_usage": 2.5}}
        elif path == "/api/v1/generation":
            doc = {"data": {"id": "gen-abc123", "total_cost": 0.0012, "provider_name": "P1", "junk": "x" * 900}}
        elif path.startswith("/api/v1/models/bad"):
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"error":"no such model"}')
            return
        else:
            self.send_response(404)
            self.end_headers()
            return
        out = json.dumps(doc).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class Orcat(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.tmp = tempfile.mkdtemp()
        cls.keys = os.path.join(cls.tmp, "keys.json")
        with open(cls.keys, "w") as f:
            json.dump({"openrouter": {"base_url": "http://127.0.0.1:%d/api/v1" % cls.srv.server_port,
                                      "headers": {"Authorization": "Bearer sk-or-SECRET"}}}, f)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def run_tool(self, req, keys=None, raw=None):
        Fake.seen.clear()
        env = dict(os.environ, ORCAT_KEYS=keys or self.keys)
        p = subprocess.run([sys.executable, "-B", RUN], input=raw if raw is not None else json.dumps(req),
                           capture_output=True, text=True, env=env, timeout=30)
        return p

    def ok(self, req):
        p = self.run_tool(req)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_models_filters_sorts_and_limits(self):
        r = self.ok({"op": "models", "sort": "price"})
        self.assertEqual([m["id"] for m in r["items"]][:3], ["c/free", "a/cheap", "b/big"])
        self.assertEqual({m["id"] for m in r["items"]}, {"c/free", "a/cheap", "b/big", "d/unpriced", "e/router"})
        self.assertEqual({m["id"] for m in r["items"][3:]}, {"d/unpriced", "e/router"})        # unknown prices last; -1 is not cheapest
        r = self.ok({"op": "models", "input_modality": "image"})
        self.assertEqual([m["id"] for m in r["items"]], ["b/big"])
        r = self.ok({"op": "models", "min_context": 30000, "sort": "context"})
        self.assertEqual([m["id"] for m in r["items"]], ["b/big", "c/free"])
        r = self.ok({"op": "models", "max_prompt_price": 0.000005})
        self.assertEqual({m["id"] for m in r["items"]}, {"a/cheap", "c/free"})     # an unpriced or -1 model is not "cheap"
        r = self.ok({"op": "models", "query": "VISION"})
        self.assertEqual([m["id"] for m in r["items"]], ["b/big"])
        r = self.ok({"op": "models", "sort": "newest", "limit": 2})
        self.assertEqual(([m["id"] for m in r["items"]], r["truncated"]), (["b/big", "c/free"], True))

    def test_model_returns_one_and_cuts_a_long_description(self):
        r = self.ok({"op": "model", "id": "b/big"})
        self.assertEqual(r["count"], 1)
        self.assertLessEqual(len(r["items"][0]["description"]), 2001)
        p = self.run_tool({"op": "model", "id": "z/none"})
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("no model", p.stderr)

    def test_endpoints_keep_only_known_fields(self):
        r = self.ok({"op": "endpoints", "id": "a/cheap"})
        self.assertEqual(r["items"][0]["provider_name"], "P1")
        self.assertNotIn("secret", r["items"][0])

    def test_endpoints_over_the_cap_say_so_and_deep_nesting_is_cut(self):
        r = self.ok({"op": "endpoints", "id": "f/many"})
        self.assertEqual((r["count"], r["truncated"]), (100, True))
        self.assertLess(len(json.dumps(r)), 120_000)                 # 5000-deep nesting did not crash or pass through

    def test_dot_segments_never_reach_the_server(self):
        for i in ("../..", "../credits", "./a", "a/..", "a/.", "../x", "a/b/.."):
            for op in ("model", "endpoints"):
                p = self.run_tool({"op": op, "id": i})
                self.assertNotEqual(p.returncode, 0, (op, i))
                self.assertEqual(Fake.seen, [], (op, i))

    def test_providers_credits_generation(self):
        self.assertEqual(self.ok({"op": "providers"})["items"][0]["slug"], "p1")
        self.assertEqual(self.ok({"op": "credits"})["items"][0]["remaining"], 7.5)
        g = self.ok({"op": "generation", "id": "gen-abc123"})["items"][0]
        self.assertEqual(g["total_cost"], 0.0012)
        self.assertNotIn("junk", g)
        self.assertIn("id=gen-abc123", Fake.seen[0][0])

    def test_only_gets_and_the_key_is_sent_but_never_printed(self):
        p = self.run_tool({"op": "credits"})
        self.assertEqual(Fake.seen[0][1].get("Authorization"), "Bearer sk-or-SECRET")
        self.assertNotIn("SECRET", p.stdout + p.stderr)
        bad = self.run_tool({"op": "endpoints", "id": "bad/model"})
        self.assertNotEqual(bad.returncode, 0)
        self.assertNotIn("SECRET", bad.stdout + bad.stderr)
        self.assertIn("HTTP 404", bad.stderr)

    def test_bad_input_is_refused_before_any_request(self):
        for req in ({"op": "nope"}, {"op": "model"}, {"op": "model", "id": "../../etc/passwd"},
                    {"op": "model", "id": "a/b?x=1"}, {"op": "model", "id": "a/b\n"}, {"op": "endpoints", "id": "a/b/c"},
                    {"op": "generation", "id": "gen/../x"}, {"op": "generation", "id": "x"},
                    {"op": "models", "limit": 0}, {"op": "models", "limit": True}, {"op": "models", "limit": 101},
                    {"op": "models", "sort": "random"}, {"op": "models", "input_modality": "smell"},
                    {"op": "models", "min_context": -1}, {"op": "models", "max_prompt_price": float("nan")},
                    {"op": "models", "query": "x" * 101}, [], "str", 3):
            p = self.run_tool(req)
            self.assertNotEqual(p.returncode, 0, req)
            self.assertEqual(Fake.seen, [], req)             # nothing reached the server

    def test_not_json_input_is_refused(self):
        p = self.run_tool(None, raw="{nope")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(Fake.seen, [])

    def test_the_input_cannot_choose_the_url_or_key(self):
        p = self.run_tool({"op": "credits", "base_url": "http://evil", "headers": {"x": "y"}})   # the desk's schema refuses extras;
        self.assertEqual(p.returncode, 0)                                                         # the tool ignores them either way
        self.assertTrue(Fake.seen[0][0].startswith("/api/v1/credits"))

    def test_a_https_base_url_is_required_outside_tests(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "keys.json"), "w") as f:
            json.dump({"openrouter": {"base_url": "http://openrouter.ai/api/v1", "headers": {}}}, f)
        env = {k: v for k, v in os.environ.items() if k != "ORCAT_KEYS"}
        env["DESKBOX_TOOL_DIR"] = d
        p = subprocess.run([sys.executable, "-B", RUN], input='{"op":"credits"}', capture_output=True, text=True, env=env, timeout=30)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("https", p.stderr)

    def test_a_missing_openrouter_entry_is_refused(self):
        keys = os.path.join(self.tmp, "other.json")
        with open(keys, "w") as f:
            json.dump({"other": {"base_url": "https://x", "headers": {}}}, f)
        p = self.run_tool({"op": "credits"}, keys=keys)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("openrouter", p.stderr)

    def test_deeply_nested_json_input_is_refused_without_a_traceback(self):
        p = self.run_tool(None, raw="[" * 10000 + "]" * 10000)
        self.assertEqual(p.returncode, 1)
        self.assertNotIn("Traceback", p.stderr)
        self.assertEqual(Fake.seen, [])

    def test_reply_over_max_out_is_halved_until_it_fits_and_marked_truncated(self):
        saved = list(MODELS["data"])
        try:
            MODELS["data"] = [
                {"id": f"m/item-{i:03d}", "name": "N" * 250, "context_length": 8000,
                 "supported_parameters": [f"p{j}_" + "x" * 280 for j in range(25)]}
                for i in range(25)
            ]
            r = self.ok({"op": "models", "limit": 25})
            self.assertTrue(r["truncated"])
            self.assertLess(r["count"], 25)
            self.assertEqual(r["count"], len(r["items"]))
            self.assertLessEqual(len(json.dumps(r)), 120_000)
        finally:
            MODELS["data"] = saved


if __name__ == "__main__":
    unittest.main()
