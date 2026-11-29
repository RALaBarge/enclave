"""sbx-run's own logic with a stand-in for bubblewrap (bwrap_args is replaced by a plain python process), so no namespaces
are needed: python3 -B sbx/test_sbx_run.py. The isolation flags are covered by test_tools.py and the smoke test."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import textwrap
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "common"))
import toollist  # noqa: E402,F401  the repo's copy, loaded before sbx-run can reach for /opt/sbx's
loader = importlib.machinery.SourceFileLoader("sbx_run_logic", os.path.join(HERE, "sbx-run"))
spec = importlib.util.spec_from_loader("sbx_run_logic", loader)
sbx_run = importlib.util.module_from_spec(spec)
loader.exec_module(sbx_run)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tools = os.path.join(self.tmp, "tools")
        os.mkdir(self.tools)
        self.script = os.path.join(self.tmp, "tool.py")
        self.listf = os.path.join(self.tmp, "tools.list")
        for name, val in (("TOOLS", self.tools), ("TOOLLIST", self.listf), ("WORK", self.tmp)):
            old = getattr(sbx_run, name)
            setattr(sbx_run, name, val)
            self.addCleanup(setattr, sbx_run, name, old)
        old = sbx_run.bwrap_args
        sbx_run.bwrap_args = lambda tool_dir, in_dir, out_dir, network=False, work=None: [sys.executable, "-B", self.script, out_dir]
        self.addCleanup(setattr, sbx_run, "bwrap_args", old)

    def tool(self, body, listed="t 10"):
        with open(self.script, "w") as f:
            f.write(textwrap.dedent(body))
        d = os.path.join(self.tools, "t")
        os.makedirs(d, exist_ok=True)
        run = os.path.join(d, "run")
        open(run, "w").write("#!/bin/sh\n")
        os.chmod(run, os.stat(run).st_mode | stat.S_IXUSR)
        open(self.listf, "w").write(listed + "\n")

    def main(self, req):
        raw = req if isinstance(req, bytes) else json.dumps(req).encode()
        stdin = type("S", (), {"buffer": io.BytesIO(raw)})()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            old, sys.stdin = sys.stdin, stdin
            try:
                rc = sbx_run.main()
            finally:
                sys.stdin = old
        return rc, out.getvalue()


class Pipes(Base):
    def test_a_tool_that_answers_before_it_has_read_its_input_does_not_deadlock(self):
        # 200 KiB goes out before any of the 300 KiB input is read. Writing all of stdin first, then reading stdout, wedged
        # both ends on full pipes until the timeout killed the tool (exit 9).
        self.tool("""
            import sys
            sys.stdout.write('"' + 'a' * 200000 + '"')
            sys.stdout.flush()
            sys.stdin.read()
        """)
        t = time.time()
        rc, out = self.main({"tool": "t", "input": {"blob": "x" * 300000}, "timeout_s": 10})
        self.assertEqual(rc, 0)
        self.assertEqual(len(json.loads(out)["output"]), 200000)
        self.assertLess(time.time() - t, 8)

    def test_a_tool_that_closes_its_stdin_early_is_not_an_error(self):
        self.tool("""
            import os, sys
            os.close(0)
            print('{"ok": 1}')
        """)
        rc, out = self.main({"tool": "t", "input": {"blob": "x" * 300000}})
        self.assertEqual((rc, json.loads(out)["output"]), (0, {"ok": 1}))

    def test_a_hung_tool_is_killed_at_the_timeout(self):
        self.tool("import time\ntime.sleep(60)\n", listed="t 1")
        t = time.time()
        self.assertEqual(self.main({"tool": "t", "timeout_s": 1})[0], 9)
        self.assertLess(time.time() - t, 8)

    def test_stdout_flood_is_exit_4_timeout_is_clamped_and_bwrap_error_is_7(self):
        self.tool(f"import sys, time\nsys.stdout.write('x' * {sbx_run.MAX_OUT + 10000})\nsys.stdout.flush()\ntime.sleep(30)\n")
        t0 = time.time()
        self.assertEqual(self.main({"tool": "t", "timeout_s": 10}), (4, ""))
        self.assertLess(time.time() - t0, 3)

        self.tool("import time\ntime.sleep(10)\n", listed="t 1")
        t0 = time.time()
        self.assertEqual(self.main({"tool": "t", "timeout_s": 60}), (9, ""))
        self.assertLess(time.time() - t0, 3)

        self.tool("import sys\nsys.stderr.write('bwrap: execvp failed\\n')\nsys.exit(1)\n")
        self.assertEqual(self.main({"tool": "t"}), (7, ""))


class Envelope(Base):
    def test_output_that_is_not_json_or_absurdly_nested_is_exit_6_not_a_crash(self):
        self.tool("print('nope')")
        self.assertEqual(self.main({"tool": "t"})[0], 6)
        self.tool("import sys\nsys.stdout.write('[' * 100000 + ']' * 100000)")
        self.assertEqual(self.main({"tool": "t"})[0], 6)

    def test_request_edge_cases_are_exit_2_or_3_or_11(self):
        self.tool("print('{}')")
        for bad in (b"{nope", b"[]", b'{"tool": 3}', b'{"tool": "t\n"}', b'{"tool": "T"}',
                    b'{"tool": "t", "timeout_s": Infinity}', b'{"tool": "t", "timeout_s": NaN}',
                    b'{"tool": "t", "timeout_s": "x"}', b'{"tool": "t", "files": []}',
                    b'{"tool": "t", "input": ' + b"[" * 100000 + b"]" * 100000 + b"}"):
            self.assertEqual(self.main(bad)[0], 2, bad[:60])
        self.assertEqual(self.main({"tool": "nope"})[0], 3)
        self.assertEqual(self.main(b" " * ((1 << 20) + 1))[0], 11)

    def test_input_file_names_are_checked_whole(self):
        self.tool("print('{}')")
        for name in ("a\n", ".hidden", "../x", "a/b", "x" * 129, ""):
            self.assertEqual(self.main({"tool": "t", "files": {name: "aGk="}})[0], 2, repr(name))
        self.assertEqual(self.main({"tool": "t", "files": {"ok.txt": "!!!"}})[0], 2)
        self.assertEqual(self.main({"tool": "t", "files": {"ok.txt": "aGk="}})[0], 0)


class OutputFiles(Base):
    def collect(self, setup):
        out = os.path.join(self.tmp, "out")
        shutil.rmtree(out, True)
        os.mkdir(out)
        setup(out)
        return sbx_run.collect_out(out)

    def test_good_files_are_collected(self):
        files = self.collect(lambda d: open(os.path.join(d, "a.txt"), "w").write("hi"))
        self.assertEqual(files, {"a.txt": "aGk="})

    def test_bad_output_files_are_refused(self):
        def newline(d):
            open(os.path.join(d, "out.txt\n"), "w").write("x")

        def link(d):
            os.symlink("/etc/passwd", os.path.join(d, "l.txt"))

        def many(d):
            for i in range(17):
                open(os.path.join(d, "f%d" % i), "w").write("x")

        def big(d):
            open(os.path.join(d, "big"), "wb").write(b"x" * ((sbx_run.MAX_OUT // 2) + 1))

        def subdir(d):
            os.mkdir(os.path.join(d, "sub"))

        for setup in (newline, link, many, big, subdir):
            with self.assertRaises(ValueError, msg=setup.__name__):
                self.collect(setup)

    def test_a_tool_writing_a_bad_file_exits_10_and_prints_nothing(self):
        self.tool("""
            import os, sys
            open(os.path.join(sys.argv[1], "out.txt\\n"), "w").write("x")
            print('{}')
        """)
        rc, out = self.main({"tool": "t"})
        self.assertEqual((rc, out), (10, ""))


class FailureMapping(Base):
    def test_exit_codes_are_mapped_and_stderr_text_never_travels(self):
        for code, want in ((21, 21), (5, 5), (3, 5), (7, 5), (137, 8)):
            self.tool("import sys\nsys.stderr.write('SECRET path /etc/x')\nsys.exit(%d)" % code)
            rc, out = self.main({"tool": "t"})
            self.assertEqual((rc, out), (want, ""), code)


if __name__ == "__main__":
    unittest.main()
