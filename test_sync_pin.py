#!/usr/bin/env python3
"""sync.py --pin and the pin check, on a scratch copy of the tree: python3 test_sync_pin.py"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.abspath(__file__))
PIN_LINE = re.compile(r"^[ \t]+run_sha256:.*\n", re.M)


def contracts(tree):
    out = []
    for kind in ("tools", "desk-tools"):
        base = os.path.join(tree, kind)
        for n in sorted(os.listdir(base)):
            p = os.path.join(base, n, "tcs.yaml")
            if os.path.isfile(p):
                out.append(p)
    return out


class Pins(unittest.TestCase):
    def setUp(self):
        self.tree = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tree, True)
        ign = shutil.ignore_patterns(".git", "__pycache__", "*.pyc")
        for d in ("common", "tools", "desk-tools"):
            shutil.copytree(os.path.join(ROOT, d), os.path.join(self.tree, d), ignore=ign)
        os.makedirs(os.path.join(self.tree, "harness"))
        shutil.copytree(os.path.join(ROOT, "harness", "stub"), os.path.join(self.tree, "harness", "stub"), ignore=ign)
        shutil.copy(os.path.join(ROOT, "sync.py"), self.tree)
        self.unpin()

    def unpin(self):
        for p in contracts(self.tree):
            s = open(p).read()
            s = re.sub(r"\n*^integrity:[ \t]*\n(?:[ \t]+.*\n|[ \t]*\n)*", "\n", s, flags=re.M)
            open(p, "w").write(s)

    def sync(self, *args):
        return subprocess.run([sys.executable, os.path.join(self.tree, "sync.py"), *args], capture_output=True, text=True, cwd=self.tree)

    def test_unpinned_tools_are_refused_then_pin_fixes_all_of_them(self):
        r = self.sync("--check")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout.count("not pinned:"), len(contracts(self.tree)))
        r = self.sync("--pin")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.sync("--check").returncode, 0, self.sync("--check").stdout)
        for p in contracts(self.tree):
            self.assertRegex(open(p).read(), r'(?m)^integrity:\n  run_sha256: "[0-9a-f]{64}"$', p)

    def test_pin_is_the_hash_of_the_bytes_deploy_writes(self):
        self.sync("--pin")
        run = open(os.path.join(self.tree, "desk-tools", "orcat", "run.py"), "rb").read()
        want = hashlib.sha256(run).hexdigest()
        self.assertIn('run_sha256: "%s"' % want, open(os.path.join(self.tree, "desk-tools", "orcat", "tcs.yaml")).read())
        dest = os.path.join(self.tree, "deployed")
        self.assertEqual(self.sync("--deploy", dest).returncode, 0)
        for n in os.listdir(dest):
            got = hashlib.sha256(open(os.path.join(dest, n, "run.py"), "rb").read()).hexdigest()
            self.assertIn('run_sha256: "%s"' % got, open(os.path.join(dest, n, "tcs.yaml")).read(), n)   # every deployed script matches its pin

    def test_pin_twice_changes_nothing(self):
        self.sync("--pin")
        before = {p: open(p).read() for p in contracts(self.tree)}
        r = self.sync("--pin")
        self.assertIn("0 contract(s) changed", r.stdout)
        self.assertEqual(before, {p: open(p).read() for p in contracts(self.tree)})

    def test_an_edited_core_tool_is_a_stale_pin_until_repinned(self):
        self.sync("--pin")
        with open(os.path.join(self.tree, "desk-tools", "orcat", "run.py"), "a") as f:
            f.write("# changed\n")
        r = self.sync("--check")
        self.assertEqual(r.returncode, 1)
        self.assertIn("stale pin:          desk-tools/orcat", r.stdout)
        self.assertNotIn("desk-tools/fanout", r.stdout)
        self.assertEqual(self.sync("--deploy", os.path.join(self.tree, "d2")).returncode, 1)       # deploy refuses too
        self.assertFalse(os.path.exists(os.path.join(self.tree, "d2", "orcat")))
        self.sync("--pin")
        self.assertEqual(self.sync("--check").returncode, 0)

    def test_changing_the_stub_makes_every_sandbox_tool_stale(self):
        self.sync("--pin")
        p = os.path.join(self.tree, "harness", "stub", "run.py")
        open(p, "a").write("# changed\n")
        r = self.sync("--check")
        self.assertEqual(r.stdout.count("stale pin:          tools/"), 10)
        self.assertNotIn("stale pin:          desk-tools", r.stdout)

    def test_pin_keeps_the_rest_of_the_contract_and_an_interpreter_pin(self):
        self.sync("--pin")
        p = os.path.join(self.tree, "desk-tools", "orcat", "tcs.yaml")
        s = open(p).read()
        s = s.replace("integrity:\n", "integrity:\n  interpreter_sha256: \"" + "ab" * 32 + "\"\n")
        s += "# trailing note\n" if not s.endswith("# trailing note\n") else ""
        open(p, "w").write(s)
        with open(os.path.join(self.tree, "desk-tools", "orcat", "run.py"), "a") as f:
            f.write("# changed\n")
        self.sync("--pin")
        t = open(p).read()
        self.assertIn("interpreter_sha256: \"" + "ab" * 32 + "\"", t)
        self.assertEqual(len(PIN_LINE.findall(t)), 1)
        self.assertTrue(t.startswith("name: orcat"))
        self.assertEqual(self.sync("--check").returncode, 0)

    def test_pin_refuses_when_the_tree_has_other_problems(self):
        os.remove(os.path.join(self.tree, "desk-tools", "orcat", "run.py"))
        r = self.sync("--pin")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("pinned ", r.stdout.replace("not pinned", ""))
        self.assertNotIn("run_sha256", open(os.path.join(self.tree, "desk-tools", "fanout", "tcs.yaml")).read())   # nothing was written


if __name__ == "__main__":
    unittest.main()
