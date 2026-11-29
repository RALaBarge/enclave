"""sbx-fetch-gate run for real against a fake `bws` and temp directories: python3 -B image/test_fetch_gate.py

This used to pull the regex out of the script's text and test the regex alone; now the script itself decides."""
import json
import os
import stat
import subprocess
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sbx-fetch-gate.sh")
GOOD = "http://192.168.1.199:9011 " + "a" * 48


class FetchGate(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.tools = os.path.join(self.d, "tools")
        for t in ("page", "fetch", "greet"):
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

    def run_script(self, value=None, token="tok\n", body=None, rc=0):
        self.fake_bws(body if body is not None else json.dumps([{"key": "SBX_GATE", "value": value}, {"key": "X", "value": "y"}]), rc)
        with open(self.token, "w") as f:
            f.write(token)
        env = dict(os.environ, PATH=self.bin + ":" + os.environ["PATH"], SBX_TOKEN_FILE=self.token, SBX_BWS_ENV=self.env,
                   SBX_TOOLS=self.tools, SBX_GATE_OWNER="")
        return subprocess.run(["sh", SCRIPT], capture_output=True, text=True, env=env, timeout=30)

    def gate(self, tool):
        p = os.path.join(self.tools, tool, "gate")
        return open(p).read() if os.path.exists(p) else None

    def test_accepted_values_are_written_to_page_and_fetch_only_at_0640(self):
        for v in (GOOD, "http://win11.lan:9011 " + "Ab0-_" * 8, "http://h:1 " + "x" * 32 + "\n", "http://h:1 " + "x" * 128):
            with self.subTest(v=v[:30]):
                p = self.run_script(v)
                self.assertEqual(p.returncode, 0, p.stderr)
                for t in ("page", "fetch"):
                    self.assertEqual(self.gate(t), v.strip() + "\n")
                    self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.tools, t, "gate")).st_mode), 0o640)
                self.assertIsNone(self.gate("greet"))
                self.assertEqual([f for f in os.listdir(os.path.join(self.tools, "page")) if f != "gate"], [])

    def test_refused_values_remove_the_gate_files_and_exit_0(self):
        for v in ("", "SBX_GATE", "http://h:9011", "http://h:9011 " + "a" * 31, "http://h:9011 " + "a" * 129,
                  "https://h:9011 " + "a" * 40, "http://h " + "a" * 40, "http://h:123456 " + "a" * 40,
                  "http://u@h:9011 " + "a" * 40, "http://h:9011 " + "a" * 20 + " " + "a" * 20,
                  "http://h:9011  " + "a" * 40, "http://h:9011 " + "a" * 40 + " extra"):
            with self.subTest(v=v[:30]):
                self.assertEqual(self.run_script(GOOD).returncode, 0)
                p = self.run_script(v)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertIn("gate files removed", p.stderr)
                self.assertIsNone(self.gate("page"))
                self.assertIsNone(self.gate("fetch"))

    def test_a_duplicated_secret_is_refused(self):
        self.run_script(GOOD)
        p = self.run_script(body=json.dumps([{"key": "SBX_GATE", "value": GOOD}] * 2))
        self.assertEqual(p.returncode, 0)
        self.assertIsNone(self.gate("page"))

    def test_no_token_removes_the_files(self):
        self.run_script(GOOD)
        p = self.run_script(GOOD, token="# comment only\n")
        self.assertEqual(p.returncode, 0)
        self.assertIsNone(self.gate("fetch"))

    def test_bitwarden_failing_leaves_the_files_and_fails(self):
        self.run_script(GOOD)
        p = self.run_script(body="", rc=3)
        self.assertEqual(p.returncode, 1)
        self.assertIn("gate files unchanged", p.stderr)
        self.assertEqual(self.gate("page"), GOOD + "\n")


if __name__ == "__main__":
    unittest.main()
