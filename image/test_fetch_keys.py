"""sbx-fetch-keys against a fake `bws` and temp directories: python3 -B image/test_fetch_keys.py"""
import json
import os
import stat
import subprocess
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sbx-fetch-keys.sh")
KEY = "sk-or-v1-" + "a1b2c3d4" * 4


class FetchKeys(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.tools = os.path.join(self.d, "tools")
        for t in ("fanout", "orcat", "memq"):
            os.makedirs(os.path.join(self.tools, t))
        self.token = os.path.join(self.d, "bws-token")
        self.env = os.path.join(self.d, "bws.env")
        with open(self.env, "w") as f:
            f.write("BWS_PROJECT_ID=proj\n")
        self.bin = os.path.join(self.d, "bin")
        os.makedirs(self.bin)

    def fake_bws(self, body, rc=0):
        p = os.path.join(self.bin, "bws")
        with open(p, "w") as f:
            f.write("#!/bin/sh\n[ \"$BWS_ACCESS_TOKEN\" = tok ] || exit 9\ncat <<'EOF'\n%s\nEOF\nexit %d\n" % (body, rc))
        os.chmod(p, 0o755)

    def run_script(self, token="tok\n"):
        with open(self.token, "w") as f:
            f.write(token)
        env = dict(os.environ, PATH=self.bin + ":" + os.environ["PATH"], SBX_TOKEN_FILE=self.token, SBX_BWS_ENV=self.env,
                   SBX_DESK_TOOLS=self.tools, SBX_KEYS_OWNER="")
        return subprocess.run(["sh", SCRIPT], capture_output=True, text=True, env=env, timeout=30)

    def keys(self, tool):
        with open(os.path.join(self.tools, tool, "keys.json")) as f:
            return json.load(f)

    def test_writes_fanout_and_orcat_only_with_mode_0600(self):
        self.fake_bws(json.dumps([{"key": "OPENROUTER_API_KEY", "value": KEY}, {"key": "OTHER", "value": "x"}]))
        p = self.run_script()
        self.assertEqual(p.returncode, 0, p.stderr)
        for t in ("fanout", "orcat"):
            self.assertEqual(self.keys(t)["openrouter"]["headers"]["Authorization"], "Bearer " + KEY)
            self.assertEqual(self.keys(t)["openrouter"]["base_url"], "https://openrouter.ai/api/v1")
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.tools, t, "keys.json")).st_mode), 0o600)
        self.assertFalse(os.path.exists(os.path.join(self.tools, "memq", "keys.json")))   # not a tool that calls OpenRouter
        self.assertNotIn(KEY, p.stdout + p.stderr)

    def test_other_entries_in_keys_json_are_kept_and_a_stale_key_is_replaced(self):
        with open(os.path.join(self.tools, "fanout", "keys.json"), "w") as f:
            json.dump({"claude_cli": {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "t"}},
                       "openrouter": {"base_url": "https://evil", "headers": {"Authorization": "Bearer old"}}}, f)
        self.fake_bws(json.dumps([{"key": "OPENROUTER_API_KEY", "value": KEY}]))
        self.assertEqual(self.run_script().returncode, 0)
        k = self.keys("fanout")
        self.assertEqual(k["claude_cli"]["env"]["CLAUDE_CODE_OAUTH_TOKEN"], "t")
        self.assertEqual(k["openrouter"]["base_url"], "https://openrouter.ai/api/v1")
        self.assertEqual(k["openrouter"]["headers"]["Authorization"], "Bearer " + KEY)

    def test_no_token_or_no_secret_leaves_files_alone_and_succeeds(self):
        path = os.path.join(self.tools, "orcat", "keys.json")
        with open(path, "w") as f:
            f.write('{"openrouter": "keep"}')
        self.fake_bws("[]")
        self.assertEqual(self.run_script(token="# only a comment\n").returncode, 0)
        p = self.run_script()
        self.assertEqual(p.returncode, 0)
        self.assertIn("no OPENROUTER_API_KEY", p.stderr)
        with open(path) as f:
            self.assertEqual(f.read(), '{"openrouter": "keep"}')

    def test_bad_answers_and_bad_keys_change_nothing_and_fail(self):
        path = os.path.join(self.tools, "fanout", "keys.json")
        with open(path, "w") as f:
            f.write("{}")
        for body, rc in (("not json", 0), ('{"a": 1}', 0), ("[]", 3),
                         (json.dumps([{"key": "OPENROUTER_API_KEY", "value": "short"}]), 0),
                         (json.dumps([{"key": "OPENROUTER_API_KEY", "value": KEY + "\n" + KEY}]), 0),
                         (json.dumps([{"key": "OPENROUTER_API_KEY", "value": KEY}, {"key": "OPENROUTER_API_KEY", "value": KEY}]), 0)):
            self.fake_bws(body, rc)
            p = self.run_script()
            self.assertEqual(p.returncode, 1, (body, p.stderr))
            with open(path) as f:
                self.assertEqual(f.read(), "{}", body)

    def test_a_wrong_token_is_a_failure_not_a_silent_skip(self):
        self.fake_bws(json.dumps([{"key": "OPENROUTER_API_KEY", "value": KEY}]))
        self.assertEqual(self.run_script(token="wrong\n").returncode, 1)


if __name__ == "__main__":
    unittest.main()
