"""sbx-sync-models against a fake OpenRouter catalog and a fake bridge that lists Pi's built-ins plus models.json entries,
as Pi does: python3 -B image/test_sync_models.py"""
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sbx-sync-models.py")
COMPAT = {"supportsDeveloperRole": False, "thinkingFormat": "openrouter", "supportsStrictMode": True}
BUILTIN = [{"provider": "openrouter", "id": i, "compat": COMPAT} for i in ("a/old", "b/old", "c/old")] + \
          [{"provider": "deepseek", "id": "deepseek-flash"}]


def cat(i, **kw):
    m = {"id": i, "name": "N " + i, "context_length": 100000, "pricing": {"prompt": "0.000003", "completion": "0.000015"},
         "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
         "top_provider": {"max_completion_tokens": 8000}, "supported_parameters": ["reasoning", "tools"]}
    m.update(kw)
    return m


class Fake(BaseHTTPRequestHandler):
    catalog = []
    agent_dir = ""
    fail = set()                      # "catalog" or "bridge"
    deleted = []

    def log_message(self, *a):
        pass

    def _send(self, code, doc):
        out = json.dumps(doc).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        if self.path == "/models":
            return self._send(500, {}) if "catalog" in Fake.fail else self._send(200, {"data": Fake.catalog})
        self._send(404, {})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        if "bridge" in Fake.fail:
            return self._send(500, {})
        if self.path == "/sessions":
            return self._send(200, {"id": "0123456789ab"})
        if self.path.startswith("/sessions/0123456789ab/command"):
            models = list(BUILTIN)
            try:                                   # Pi lists what models.json adds, on the provider it names
                with open(os.path.join(Fake.agent_dir, "models.json")) as f:
                    for prov, p in json.load(f).get("providers", {}).items():
                        models += [{"provider": prov, "id": m["id"]} for m in p.get("models", [])]
            except (OSError, ValueError):
                pass
            return self._send(200, {"success": True, "data": {"models": models}})
        self._send(404, {})

    def do_DELETE(self):
        Fake.deleted.append(self.path)
        self._send(200, {})


class Sync(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        Fake.agent_dir = self.dir
        Fake.fail = set()
        Fake.deleted = []
        Fake.catalog = [cat("a/old"), cat("b/old"), cat("g/new"), cat("g/new:batch", pricing={"prompt": "0.0000015", "completion": "0.0000075"})]

    def run_sync(self):
        base = "http://127.0.0.1:%d" % self.srv.server_port
        env = dict(os.environ, SBX_MODELS_URL=base + "/models", SBX_BRIDGE_URL=base, SBX_AGENT_DIR=self.dir, SBX_OWNER="",
                   SBX_FW_POLICY=os.path.join(self.dir, "policy.json"))
        return subprocess.run([sys.executable, "-B", SCRIPT], capture_output=True, text=True, env=env, timeout=60)

    def models(self):
        with open(os.path.join(self.dir, "models.json")) as f:
            return json.load(f)["providers"]["openrouter"]["models"]

    def test_adds_only_what_pi_lacks_with_price_per_million_and_the_shared_compat(self):
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stderr)
        ms = {m["id"]: m for m in self.models()}
        self.assertEqual(set(ms), {"g/new"})        # a/old and b/old are Pi's own; :batch variants are not for chat
        g = ms["g/new"]
        self.assertEqual((g["cost"]["input"], g["cost"]["output"]), (3.0, 15.0))
        self.assertEqual((g["contextWindow"], g["maxTokens"], g["reasoning"], g["input"]), (100000, 8000, True, ["text", "image"]))
        self.assertEqual(g["compat"], COMPAT)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, "models.json")).st_mode), 0o600)
        self.assertEqual(Fake.deleted, ["/sessions/0123456789ab"])        # the throwaway session is removed

    def test_a_second_run_changes_nothing_and_adds_no_duplicates(self):
        self.run_sync()
        first = open(os.path.join(self.dir, "models.json")).read()
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("nothing to change", p.stdout)
        self.assertEqual(open(os.path.join(self.dir, "models.json")).read(), first)
        self.assertEqual(len(self.models()), 1)

    def test_a_dropped_model_goes_a_new_one_arrives_and_pis_own_never_does(self):
        self.run_sync()
        Fake.catalog = [cat("a/old"), cat("g/newer")]                    # g/new, g/new:batch and b/old are gone upstream
        self.run_sync()
        self.assertEqual({m["id"] for m in self.models()}, {"g/newer"})
        self.assertEqual(set(json.load(open(os.path.join(self.dir, "models.sync.json")))["ids"]), {"g/newer"})

    def test_hand_written_entries_and_other_providers_are_left_alone(self):
        with open(os.path.join(self.dir, "models.json"), "w") as f:
            json.dump({"$schema": "x", "providers": {"ollama": {"baseUrl": "http://h/v1", "models": [{"id": "q"}]},
                                                     "openrouter": {"models": [{"id": "mine/hand", "name": "H"}]}}}, f)
        self.run_sync()
        cfg = json.load(open(os.path.join(self.dir, "models.json")))
        self.assertEqual(cfg["$schema"], "x")
        self.assertEqual(cfg["providers"]["ollama"]["models"], [{"id": "q"}])
        self.assertIn("mine/hand", {m["id"] for m in cfg["providers"]["openrouter"]["models"]})
        Fake.catalog = [cat("a/old")]                                     # everything of ours is dropped upstream
        self.run_sync()
        left = json.load(open(os.path.join(self.dir, "models.json")))["providers"]["openrouter"]["models"]
        self.assertEqual([m["id"] for m in left], ["mine/hand"])

    def test_models_pi_cannot_chat_with_or_cannot_price_are_skipped(self):
        Fake.catalog = [
            cat("r/router", pricing={"prompt": "-1", "completion": "-1"}),          # variable price
            cat("r/noprice", pricing={}),
            cat("r/image-only", architecture={"input_modalities": ["text"], "output_modalities": ["image"]}),
            cat("r/tiny", context_length=100),
            cat("r/bad id", ),
            cat("r/ok", pricing={"prompt": "0", "completion": "0"}),                # free is a price
            "not a dict", None, {"id": 5},
        ]
        Fake.catalog[4]["id"] = "r/bad id with spaces\n"
        p = self.run_sync()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual({m["id"] for m in self.models()}, {"r/ok"})

    def test_when_the_catalog_or_the_bridge_is_down_nothing_changes(self):
        self.run_sync()
        before = open(os.path.join(self.dir, "models.json")).read()
        for what in ("catalog", "bridge"):
            Fake.fail = {what}
            Fake.catalog = [cat("z/other")]
            p = self.run_sync()
            self.assertEqual(p.returncode, 1, what)
            self.assertEqual(open(os.path.join(self.dir, "models.json")).read(), before, what)

    def test_an_empty_catalog_does_not_wipe_the_list(self):
        self.run_sync()
        before = open(os.path.join(self.dir, "models.json")).read()
        Fake.catalog = []
        self.assertEqual(self.run_sync().returncode, 1)
        self.assertEqual(open(os.path.join(self.dir, "models.json")).read(), before)

    # Listing Pi's models opens a bridge session, and a new session locks the firewall down: never while the operator
    # has the build window open.
    def policy(self, active, until):
        with open(os.path.join(self.dir, "policy.json"), "w") as f:
            json.dump({"active": active, "active_until": until}, f)

    def test_an_open_build_window_skips_the_run_without_touching_the_bridge(self):
        for until in (0, 4102444800):                         # no end, and an end in 2100
            with self.subTest(until=until):
                self.policy("build", until)
                p = self.run_sync()
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("build firewall window is open", p.stdout)
                self.assertFalse(os.path.exists(os.path.join(self.dir, "models.json")))
                self.assertEqual(Fake.deleted, [])            # no session was created, so none was removed

    def test_an_expired_window_or_the_session_profile_runs_as_usual(self):
        for active, until in (("build", 1), ("session", 0)):
            with self.subTest(active=active):
                self.policy(active, until)
                p = self.run_sync()
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual({m["id"] for m in self.models()}, {"g/new"})

    def test_an_unreadable_policy_does_not_stop_the_sync(self):
        with open(os.path.join(self.dir, "policy.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(self.run_sync().returncode, 0)


if __name__ == "__main__":
    unittest.main()
