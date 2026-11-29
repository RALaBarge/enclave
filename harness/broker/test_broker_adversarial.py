#!/usr/bin/env python3
"""The broker against replays, a misbehaving sandbox and jobs that end badly.

Run from the repo root:
    python3 -m unittest discover -s harness/broker -p "test_*.py"

test_broker_queue.py covers the lane, the token checks and the reset gating with run_on_sbx replaced. This file
also runs the real run_on_sbx, against a stand-in for `ssh` (a Python one-liner) that cuts its output short, floods
it, hangs, or exits with each of sbx-run's codes.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("SBX_HOST", "192.0.2.10")
os.environ.setdefault("SBX_KEY", os.path.join(HERE, "test-key"))
os.environ["SBX_RESET_CMD"] = ""
os.environ["SBX_GATE_SOCKET"] = ""
sys.path.insert(0, HERE)
import sbx_broker  # noqa: E402

OK_ENVELOPE = b'{"output": {}, "files": {}}'
KEY = b"0123456789abcdef-adversarial"
_n = [0]


def signed(job_id=None, attempt=1, tool="greet", now=None):
    _n[0] += 1
    job_id = job_id or "adv-%d" % _n[0]
    ts = int(now if now is not None else time.time())
    caller = tool + "-sbx"
    return {"tool": tool, "caller": caller, "input": {}, "job_id": job_id, "attempt": attempt, "ts": ts,
            "mac": sbx_broker.job_token_mac(KEY, caller, job_id, attempt, ts)}


class Quiet(ThreadingHTTPServer):
    """Several tests drop connections on purpose; the handler's tracebacks for those are noise."""

    daemon_threads = True

    def handle_error(self, request, client_address):
        pass


class Broker(unittest.TestCase):
    """The broker's HTTP handler on loopback TCP, with run_on_sbx and the reset replaced per test."""

    PATCHED = ("TOOLLIST", "run_on_sbx", "lane", "RESET_CMD", "_run_reset", "_reset_state", "RESET_OFF",
               "JOB_KEY_PATH", "used_tokens", "MAX_TIMEOUT", "GATE_SOCKET", "log")

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        saved = {k: getattr(sbx_broker, k) for k in self.PATCHED}
        self.addCleanup(lambda: [setattr(sbx_broker, k, v) for k, v in saved.items()])
        self.tool_list = os.path.join(self.tmp, "tools.list")
        self.tools("greet 5\n")
        sbx_broker.TOOLLIST = self.tool_list
        sbx_broker.RESET_OFF = os.path.join(self.tmp, "reset-off")
        sbx_broker.JOB_KEY_PATH = os.path.join(self.tmp, "job.key")
        with open(sbx_broker.JOB_KEY_PATH, "wb") as f:
            f.write(KEY + b"\n")
        sbx_broker.used_tokens = sbx_broker.UsedTokens()
        sbx_broker.lane = sbx_broker.SerialLane(2, 5)
        sbx_broker.RESET_CMD = ""
        sbx_broker._reset_state = {"ok": True, "rc": 0, "at": None}
        sbx_broker.GATE_SOCKET = ""
        self.lines = []
        sbx_broker.log = self.lines.append
        self.ran = []

        def ok_run(request, wall_timeout):
            self.ran.append((request, wall_timeout))
            return "ok", OK_ENVELOPE
        sbx_broker.run_on_sbx = ok_run
        srv = Quiet(("127.0.0.1", 0), sbx_broker.H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_address[1]
        self.base = "http://127.0.0.1:%d" % self.port

    def tools(self, text):
        with open(self.tool_list, "w", encoding="utf-8") as f:
            f.write(text)

    def post(self, doc, timeout=10):
        r = urllib.request.Request(self.base + "/run", data=json.dumps(doc).encode(), method="POST")
        try:
            with urllib.request.urlopen(r, timeout=timeout) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def status(self):
        with urllib.request.urlopen(self.base + "/status", timeout=5) as r:
            return json.loads(r.read())

    def wait_idle(self):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if not self.status()["busy"]:
                return
            time.sleep(0.02)
        self.fail("the lane never came free")


class Replay(Broker):
    def test_the_same_token_sent_concurrently_runs_once(self):
        doc = signed(job_id="dup")
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.post(doc))) for _ in range(8)]
        [t.start() for t in threads]
        [t.join(10) for t in threads]
        self.assertEqual(sorted(c for c, _ in results), [200] + [403] * 7)
        self.assertEqual({b.get("error") for c, b in results if c == 403}, {"token_replayed"})
        self.assertEqual(len(self.ran), 1)

    def test_a_replay_after_the_job_failed_is_still_refused(self):
        sbx_broker.run_on_sbx = lambda request, wall_timeout: (self.ran.append(1), ("tool_failed", b""))[1]
        doc = signed(job_id="failed-once")
        self.assertEqual(self.post(doc), (502, {"error": "tool_failed"}))
        self.assertEqual(self.post(doc), (403, {"error": "token_replayed"}))
        self.assertEqual(len(self.ran), 1)

    def test_a_token_refused_for_a_busy_lane_is_spent_and_the_retry_is_a_new_attempt(self):
        sbx_broker.lane = sbx_broker.SerialLane(0, 5)
        started, release = threading.Event(), threading.Event()

        def blocking(request, wall_timeout):
            started.set()
            release.wait(5)
            self.ran.append(request)
            return "ok", OK_ENVELOPE
        sbx_broker.run_on_sbx = blocking
        first = threading.Thread(target=lambda: self.post(signed()))
        first.start()
        self.assertTrue(started.wait(5))
        doc = signed(job_id="busy")
        code, body = self.post(doc)
        self.assertEqual((code, body["error"], body["reason"]), (503, "lane_busy", "queue_full"))
        release.set()
        first.join(5)
        self.wait_idle()
        self.assertEqual(self.post(doc), (403, {"error": "token_replayed"}))   # a blind resend never runs
        self.assertEqual(self.post(signed(job_id="busy", attempt=2))[0], 200)
        self.assertEqual(len(self.ran), 2)

    def test_a_flood_of_fresh_tokens_does_not_make_an_old_one_replayable(self):
        # Fixed (was a bug): UsedTokens drops its oldest entry when it holds TOKEN_REMEMBER pairs, even though that token is still
        # inside its 300 s life. After enough fresh jobs the evicted (job, attempt) is accepted a second time:
        # replay protection fails open under load instead of refusing new tokens.
        sbx_broker.used_tokens = sbx_broker.UsedTokens(limit=3)
        doc = signed(job_id="old")
        self.assertEqual(self.post(doc)[0], 200)
        for _ in range(3):
            self.post(signed())          # whether these run is the fix's choice; the old token must not run again
        self.assertEqual(self.post(doc), (403, {"error": "token_replayed"}))

    def test_a_job_id_with_a_trailing_newline_is_refused(self):
        # Fixed (was a minor bug): JOB_ID_RE is used with .match and ends in `$`, which also matches before a final "\n", so
        # "job\n" passes the check; it then goes into the MAC message and into the token_replayed log line.
        # fullmatch is what the other name checks use.
        self.assertEqual(self.post(signed(job_id="job-nl\n"))[0], 400)

    def test_a_full_token_store_fails_closed_with_503_and_recovers_after_expiry(self):
        sbx_broker.used_tokens = sbx_broker.UsedTokens(limit=2)
        self.assertEqual(self.post(signed(job_id="j1"))[0], 200)
        self.assertEqual(self.post(signed(job_id="j2"))[0], 200)
        self.assertEqual(self.post(signed(job_id="j3")), (503, {"error": "token_store_full"}))
        self.assertEqual(len(self.ran), 2)

        store = sbx_broker.UsedTokens(limit=1)
        self.assertIs(store.claim("a", 1, 1000, 1000), True)
        self.assertIsNone(store.claim("b", 1, 1000, 1000))
        after = 1000 + sbx_broker.TOKEN_MAX_AGE_S + 1
        self.assertIs(store.claim("b", 1, after, after), True)


class JobsThatEndBadly(Broker):
    def test_a_run_that_raises_resets_the_sandbox_and_frees_the_lane(self):
        sbx_broker.RESET_CMD = "reset"
        resets = []
        sbx_broker._run_reset = lambda: resets.append(1) or 0

        def broken(request, wall_timeout):
            raise OSError("ssh could not start")
        sbx_broker.run_on_sbx = broken
        with self.assertRaises((urllib.error.URLError, ConnectionError, OSError)):
            self.post(signed())                       # no answer: the handler's exception drops the connection
        self.wait_idle()
        self.assertEqual(resets, [1])
        self.assertEqual(self.status()["last"]["status"], "error")
        sbx_broker.run_on_sbx = lambda request, wall_timeout: ("ok", OK_ENVELOPE)
        self.assertEqual(self.post(signed())[0], 200)  # the lane is not wedged

    def test_a_caller_that_hangs_up_still_gets_its_reset_and_frees_the_lane(self):
        sbx_broker.RESET_CMD = "reset"
        resets, started = [], threading.Event()
        sbx_broker._run_reset = lambda: resets.append(1) or 0

        def slow(request, wall_timeout):
            started.set()
            time.sleep(0.3)
            return "ok", OK_ENVELOPE
        sbx_broker.run_on_sbx = slow
        body = json.dumps(signed()).encode()
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as c:
            c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")   # close = RST
            c.sendall(b"POST /run HTTP/1.0\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
            self.assertTrue(started.wait(5))
        self.wait_idle()
        self.assertTrue(any("gone caller" in l for l in self.lines), self.lines)
        self.assertEqual(resets, [1])
        self.assertEqual(self.post(signed())[0], 200)

    def test_a_reset_that_times_out_or_cannot_start_gates_the_next_job(self):
        sbx_broker.RESET_CMD = "reset"
        for label, exc in [("timeout", subprocess.TimeoutExpired("reset", 300)), ("missing", FileNotFoundError("reset"))]:
            with self.subTest(label):
                sbx_broker._reset_state = {"ok": True, "rc": 0, "at": None}

                def failing():
                    raise exc
                sbx_broker._run_reset = failing
                self.ran.clear()
                self.assertEqual(self.post(signed())[0], 200)       # the job itself had already answered
                self.wait_idle()
                self.assertEqual((self.status()["reset"]["ok"], self.status()["reset"]["rc"]), (False, -1))
                code, body = self.post(signed())
                self.assertEqual((code, body["error"]), (503, "sandbox_not_reset"))
                self.assertEqual(len(self.ran), 1)                    # the second job never reached the sandbox

    def test_tools_list_edits_apply_to_the_next_job(self):
        self.tools("other 5\n")
        self.assertEqual(self.post(signed()), (403, {"error": "unknown_tool"}))
        self.tools("greet 5 bogus-flag\n")
        self.assertEqual(self.post(signed()), (500, {"error": "toollist_error"}))
        os.unlink(self.tool_list)
        self.assertEqual(self.post(signed()), (500, {"error": "toollist_error"}))
        self.assertEqual(self.ran, [])

    def test_the_tool_timeout_is_clamped_to_the_broker_maximum(self):
        sbx_broker.MAX_TIMEOUT = 10
        self.tools("greet 100\n")
        self.assertEqual(self.post(signed())[0], 200)
        request, wall = self.ran[0]
        self.assertEqual((request["timeout_s"], wall), (10, 25))

    def test_a_body_that_never_arrives_does_not_hold_the_lane(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as stuck:
            stuck.sendall(b"POST /run HTTP/1.0\r\nContent-Length: 100\r\n\r\n{\"tool")
            t0 = time.monotonic()
            self.assertEqual(self.post(signed(), timeout=5)[0], 200)
            self.assertLess(time.monotonic() - t0, 3)

    def test_an_oversize_request_is_refused_before_it_is_read(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as c:
            c.sendall(b"POST /run HTTP/1.0\r\nContent-Length: %d\r\n\r\n" % (sbx_broker.MAX_REQ + 1))
            head = b""
            while chunk := c.recv(4096):
                head += chunk
        self.assertTrue(head.startswith(b"HTTP/1.0 413"), head[:60])
        self.assertIn(b'"bad_size"', head)

    def test_invalid_input_files_are_refused_before_spending_the_token(self):
        doc = signed(job_id="bad-files")
        for label, bad_files in [
            ("17 files", {f"f{i}": "aGk=" for i in range(17)}),
            ("path traversal", {"../escape": "aGk="}),
            ("non-string content", {"a.txt": 123}),
        ]:
            with self.subTest(label):
                self.assertEqual(self.post(dict(doc, files=bad_files)), (400, {"error": "bad_request"}))
        self.assertEqual(self.ran, [])
        self.assertEqual(self.post(doc)[0], 200)


@unittest.skipIf(os.name == "nt", "AF_UNIX")
class GateAnswers(unittest.TestCase):
    """The broker's own client for sbx-session-gate: anything but a 200 status line is a refusal."""

    def gate(self, answer, delay=0.0):
        path = os.path.join(tempfile.mkdtemp(), "gate.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(4)
        self.addCleanup(srv.close)

        def serve():
            try:
                c, _ = srv.accept()
            except OSError:
                return
            with c:
                c.recv(4096)
                time.sleep(delay)
                if answer is not None:
                    try:
                        c.sendall(answer)
                    except (BrokenPipeError, ConnectionResetError):
                        pass                # a slow gate's answer after the broker gave up: that is the case under test
        threading.Thread(target=serve, daemon=True).start()
        return path

    def test_what_counts_as_a_lockdown(self):
        for label, answer, delay, ok in [
            ("200", b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\n{}", 0, True),
            ("hang-up without a byte", None, 0, False),
            ("a 2000 status", b"HTTP/1.0 2000 OK\r\n\r\n", 0, False),
            ("a 200 inside the body only", b"HTTP/1.0 502 Bad\r\n\r\nHTTP/1.0 200 OK", 0, False),
            ("not HTTP", b"200\r\n", 0, False),
            ("an answer after the timeout", b"HTTP/1.0 200 OK\r\n\r\n", 1.5, False),
        ]:
            with self.subTest(label):
                path = self.gate(answer, delay)
                if ok:
                    sbx_broker.gate_lockdown(path, timeout=1)
                else:
                    with self.assertRaises(sbx_broker.LockdownFailed):
                        sbx_broker.gate_lockdown(path, timeout=0.5)


class RunOnSbx(unittest.TestCase):
    """The real run_on_sbx, with `ssh` replaced by a Python one-liner that plays the sandbox."""

    def setUp(self):
        saved = (sbx_broker.ssh_cmd, sbx_broker.MAX_OUT)
        self.addCleanup(lambda: (setattr(sbx_broker, "ssh_cmd", saved[0]), setattr(sbx_broker, "MAX_OUT", saved[1])))
        self.pidfile = os.path.join(tempfile.mkdtemp(), "pid")

    def sandbox(self, body):
        code = ("import os, sys, time\nopen(%r, 'w').write(str(os.getpid()))\nsys.stdin.buffer.read()\n" % self.pidfile
                + body)
        sbx_broker.ssh_cmd = lambda: [sys.executable, "-c", code]

    def gone(self):
        with open(self.pidfile) as f:
            pid = int(f.read())
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    def run_job(self, wall=5):
        return sbx_broker.run_on_sbx({"tool": "greet", "input": {}, "files": {}, "timeout_s": 1}, wall_timeout=wall)

    def test_a_whole_envelope_is_ok(self):
        self.sandbox("sys.stdout.write('{\"output\": {\"a\": 1}, \"files\": {}}')\n")
        self.assertEqual(self.run_job(), ("ok", b'{"output": {"a": 1}, "files": {}}'))

    def test_an_envelope_cut_short_is_bad_not_partial(self):
        self.sandbox("sys.stdout.write('{\"output\": {\"a\": 1}, \"fil')\n")
        self.assertEqual(self.run_job(), ("bad_envelope", b""))

    def test_a_flood_is_cut_at_the_limit_and_the_sandbox_side_killed(self):
        sbx_broker.MAX_OUT = 100000
        self.sandbox("sys.stdout.write('x' * 300000)\nsys.stdout.flush()\ntime.sleep(30)\n")
        t0 = time.monotonic()
        self.assertEqual(self.run_job(wall=20), ("toobig", b""))
        self.assertLess(time.monotonic() - t0, 10)
        self.assertTrue(self.gone())

    def test_a_hang_is_a_timeout_and_the_sandbox_side_killed(self):
        self.sandbox("time.sleep(30)\n")
        t0 = time.monotonic()
        self.assertEqual(self.run_job(wall=1), ("timeout", b""))
        self.assertLess(time.monotonic() - t0, 5)
        self.assertTrue(self.gone())

    def test_a_big_request_to_a_sandbox_that_never_reads_is_still_a_timeout(self):
        # 200 KiB is past the pipe buffer; the old synchronous write blocked here, outside wall_timeout, holding the lane.
        sbx_broker.ssh_cmd = lambda: [sys.executable, "-c", "import time\ntime.sleep(30)\n"]
        t0 = time.monotonic()
        r = sbx_broker.run_on_sbx({"tool": "greet", "input": {"blob": "x" * 200000}, "files": {}, "timeout_s": 1}, wall_timeout=1)
        self.assertEqual(r, ("timeout", b""))
        self.assertLess(time.monotonic() - t0, 5)

    def test_exit_codes_become_reasons_and_no_sandbox_text_comes_back(self):
        for rc, want in [(9, "sandbox_timeout"), (7, "bwrap_failed"), (21, "gate_refused"), (255, "ssh_failed"),
                         (42, "rc42")]:
            with self.subTest(rc=rc):
                self.sandbox("sys.stdout.write('{\"output\": \"SANDBOX-TEXT\", \"files\": {}}')\n"
                             "sys.stderr.write('SANDBOX-TEXT')\nsys.exit(%d)\n" % rc)
                self.assertEqual(self.run_job(), (want, b""))

    def test_the_envelope_shape_is_strict(self):
        ok = lambda doc: sbx_broker.valid_envelope(doc if isinstance(doc, bytes) else json.dumps(doc).encode())
        self.assertTrue(ok({"output": None, "files": {}}))
        self.assertTrue(ok({"output": [1, "x"], "files": {"out.txt": "aGk="}}))
        for label, doc in [
            ("extra key", {"output": 1, "files": {}, "note": "x"}),
            ("no files", {"output": 1}),
            ("files not an object", {"output": 1, "files": ["a"]}),
            ("17 files", {"output": 1, "files": {"f%d" % i: "" for i in range(17)}}),
            ("a path as a name", {"output": 1, "files": {"../x": "aGk="}}),
            ("a dot name", {"output": 1, "files": {".bashrc": "aGk="}}),
            ("not base64", {"output": 1, "files": {"a": "not base64!"}}),
            ("base64 not a string", {"output": 1, "files": {"a": 5}}),
            ("not an object", [1, 2]),
            ("nested past the decoder", b'{"output": ' + b"[" * 100000 + b"]" * 100000 + b', "files": {}}'),
            ("invalid UTF-8", b'{"output": "\xff", "files": {}}'),
        ]:
            with self.subTest(label):
                self.assertFalse(ok(doc))


if __name__ == "__main__":
    unittest.main()
