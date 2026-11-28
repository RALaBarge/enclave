"""pi-bridge against a Pi that misbehaves, and against callers that do.

Run: python3 -B -m unittest discover -s harness/bridge/tests   (Linux: the sessions use FIFOs)

What these cover that test_bridge.py does not: Pi's stdout cut, trickled, oversized, nested past the decoder's limit
or not JSON at all; late and shared-id replies; timeouts that are not numbers; an SSE client resuming across a ring
eviction and across a bridge restart; an upload cut off mid-body. hostile_pi.py is the misbehaving Pi.
"""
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
from http.server import ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.dont_write_bytecode = True
import pibridge as B  # noqa: E402
import server as S  # noqa: E402

HOSTILE = os.path.join(HERE, "hostile_pi.py")


def pi_cmd(mode, log, *extra):
    return [sys.executable, "-B", HOSTILE, mode, log, *extra]


def wait_for(pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.05)
    return False


def req(base, path, method="GET", body=None, headers=None, timeout=10):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(base + path, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def kill(pid):
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


@unittest.skipUnless(B.FIFO_CHANNEL, "FIFO sessions: run under Linux")
class HostilePi(unittest.TestCase):
    mode = "plain"
    extra = ()

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.log = os.path.join(self.tmp, "pi.log")
        self.app = S.App(pi_cmd(self.mode, self.log, *self.extra), state_dir=os.path.join(self.tmp, "state"),
                         name="adv", cwd_root=self.tmp)
        self.addCleanup(self.app.reg.stop_all)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), S.make_handler(self.app))
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.base = "http://127.0.0.1:%d" % srv.server_address[1]

    def session(self):
        c, info = req(self.base, "/sessions", "POST", {"cwd": self.tmp})
        self.assertEqual(c, 201, info)
        return self.app.reg.get(info["id"])

    def received(self, kind=None):
        try:
            with open(self.log, encoding="utf-8") as f:
                cmds = [json.loads(line) for line in f]
        except OSError:
            return []
        return [c for c in cmds if kind is None or c.get("type") == kind]

    def types(self, s):
        return [m.get("type") for _, m in s.events_since(0, wait=0)]

    def prompt_and_settle(self, s, timeout=5.0):
        self.assertTrue(s.call({"type": "prompt", "message": "hi"})["success"])
        return wait_for(lambda: "agent_settled" in self.types(s) or s.exited is not None, timeout)


class Plain(HostilePi):
    def test_concurrent_calls_sharing_a_client_id_each_get_their_own_answer(self):
        # test_bridge.py's version only checks that every answer carries the shared id, which the bridge writes back
        # onto any answer; here each call has its own tag, so an answer delivered to the wrong caller shows.
        s = self.session()
        got, errors = {}, []

        def go(i):
            try:
                got[i] = s.call({"type": "get_state", "id": "SAME", "tag": i})
            except Exception as e:  # surfaced below
                errors.append(e)

        threads = [threading.Thread(target=go, args=(i,)) for i in range(6)]
        [t.start() for t in threads]
        [t.join(10) for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual({i: r["data"]["tag"] for i, r in got.items()}, {i: i for i in range(6)})
        self.assertTrue(all(r["id"] == "SAME" for r in got.values()))
        self.assertEqual(sorted(c["tag"] for c in self.received("get_state")), list(range(6)))
        self.assertEqual(len({c["id"] for c in self.received("get_state")}), 6)   # Pi never saw the shared id

    def test_a_bad_timeout_is_refused_before_anything_reaches_pi(self):
        # Fixed (was a bug): ?timeout= is parsed with float() and used after the command is written. "inf" raises OverflowError
        # from Condition.wait (500), "-1" times out at once (502) and "nan" never satisfies `left <= 0`, so the
        # call busy-waits for Pi (200 here only because this Pi answers). In all three Pi already has the command.
        s = self.session()
        for t in ("nan", "inf", "-1"):
            with self.subTest(timeout=t):
                c, body = req(self.base, "/sessions/%s/command?timeout=%s" % (s.id, t), "POST",
                              {"type": "get_state", "tag": t}, timeout=5)
                self.assertEqual(c, 400, body)
                self.assertEqual([x for x in self.received("get_state") if x.get("tag") == t], [])


    def test_a_non_numeric_last_event_id_is_a_400(self):
        s = self.session()
        c, body = req(self.base, "/sessions/%s/events" % s.id, headers={"Last-Event-ID": "abc"}, timeout=5)
        self.assertEqual(c, 400, body)

    def test_an_oversize_body_is_refused_without_starting_anything(self):
        host, port = self.base.split("//")[1].split(":")
        with socket.create_connection((host, int(port)), timeout=5) as c:
            c.sendall(b"POST /sessions HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: %d\r\n\r\n" % (S.MAX_BODY + 1))
            head = c.recv(4096)
        self.assertTrue(head.startswith(b"HTTP/1.1 400"), head[:80])
        self.assertEqual(req(self.base, "/sessions")[1], [])

    def test_sse_ids_keep_counting_past_the_ring_so_a_client_sees_the_gap(self):
        saved = B.EVENT_RING
        B.EVENT_RING = 4
        self.addCleanup(setattr, B, "EVENT_RING", saved)
        s = self.session()
        for _ in range(3):
            self.assertTrue(self.prompt_and_settle(s))
        self.assertTrue(wait_for(lambda: s.last_seq() >= 9))
        r = urllib.request.urlopen(self.base + "/sessions/%s/events?since=1" % s.id, timeout=5)
        try:
            line = ""
            while not line.startswith("id: "):
                line = r.readline().decode()
        finally:
            r.close()
        first = int(line[4:])
        # The ring kept the last four: the first id the client gets is the oldest kept, not 2, and not renumbered.
        self.assertEqual(first, s.last_seq() - 3)
        self.assertGreater(first, 2)

    def test_a_truncated_upload_leaves_the_file_it_was_replacing(self):
        # Fixed (was a bug): _upload opens the target with "wb" and copies the body into it; a body that ends early raises
        # "request body ended early" after the old contents are already gone. An upload that is cut off destroys
        # the file it was replacing (no temp file + rename).
        s = self.session()
        target = os.path.join(self.tmp, "notes.txt")
        with open(target, "w") as f:
            f.write("the good copy\n")
        host, port = self.base.split("//")[1].split(":")
        with socket.create_connection((host, int(port)), timeout=5) as c:
            c.sendall(b"POST /sessions/%s/files?path=notes.txt HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                      b"Content-Length: 1000\r\n\r\nshort" % s.id.encode())
            c.shutdown(socket.SHUT_WR)
            head = c.recv(4096)
        self.assertTrue(head.startswith(b"HTTP/1.1 400"), head[:80])
        with open(target) as f:
            self.assertEqual(f.read(), "the good copy\n")



class Deep(HostilePi):
    mode = "deep"

    def test_a_line_nested_past_the_decoder_limit_does_not_kill_the_reader(self):
        # Fixed (was a bug): Session._handle_line catches ValueError, but json.loads raises RecursionError (not a ValueError) for
        # a line nested ~10000 deep. The reader thread dies: no later event is published, the exit is never
        # noticed, and every call after it times out. Pi forwards tool-call arguments the model wrote, so the
        # nesting is the model's to choose. (_probe on reattach has the same hole.)
        s = self.session()
        self.assertTrue(self.prompt_and_settle(s), "nothing after the nested line was published")
        self.assertIn("agent_settled", self.types(s))
        self.assertEqual(s.call({"type": "get_state"}, timeout=3)["success"], True)


class Garbage(HostilePi):
    mode = "garbage"

    def test_lines_that_are_not_json_objects_are_skipped_and_the_stream_goes_on(self):
        s = self.session()
        self.assertTrue(self.prompt_and_settle(s))
        self.assertEqual(self.types(s), ["agent_start", "agent_settled"])   # nothing of the four bad lines
        self.assertEqual(len([e for e in s.stderr if e.startswith(("non-JSON", "non-object"))]), 4, list(s.stderr))
        self.assertTrue(s.call({"type": "get_state"}, timeout=3)["success"])


class Trickle(HostilePi):
    mode = "trickle"

    def test_a_line_written_a_byte_at_a_time_is_one_event(self):
        s = self.session()
        self.assertTrue(self.prompt_and_settle(s, timeout=10))
        updates = [m for _, m in s.events_since(0, wait=0) if m.get("type") == "message_update"]
        self.assertEqual([m["text"] for m in updates], ["echo: hi \U0001F600"])   # the 4-byte char split 4 ways
        self.assertEqual(list(s.stderr), [])


class BigLine(HostilePi):
    mode = "bigline"

    def test_an_oversize_line_is_dropped_and_the_next_line_still_arrives(self):
        saved = B.MAX_LINE
        B.MAX_LINE = 100000
        self.addCleanup(setattr, B, "MAX_LINE", saved)
        s = self.session()
        self.assertTrue(self.prompt_and_settle(s))
        self.assertEqual(self.types(s), ["agent_start", "agent_settled"])   # no fragment published as an event
        self.assertTrue(any("over 100000 bytes" in e for e in s.stderr), list(s.stderr))
        self.assertTrue(s.call({"type": "get_state"}, timeout=3)["success"])


class Cutoff(HostilePi):
    mode = "cutoff"

    def test_half_a_line_at_exit_is_not_an_event_and_the_exit_is(self):
        s = self.session()
        self.assertTrue(s.call({"type": "prompt", "message": "hi"})["success"])
        self.assertTrue(wait_for(lambda: s.exited is not None))
        self.assertEqual(self.types(s), ["bridge_session_exit"])
        self.assertEqual(req(self.base, "/sessions/%s/command" % s.id, "POST", {"type": "get_state"})[0], 502)


class Late(HostilePi):
    mode = "late"
    extra = ("1.5",)

    def test_a_late_reply_never_answers_the_next_call(self):
        s = self.session()
        with self.assertRaises(B.RpcError):
            s.call({"type": "get_state", "tag": "first"}, timeout=0.5)
        r = s.call({"type": "get_state", "tag": "second"}, timeout=5)
        self.assertEqual((r["data"]["n"], r["data"]["tag"]), (2, "second"))
        # The caller was told "timeout", but Pi did get the first command: a retry of it would run twice.
        self.assertEqual([c["tag"] for c in self.received("get_state")], ["first", "second"])

    def test_a_nan_timeout_is_refused_rather_than_spun_on(self):
        # Fixed (was a bug): with ?timeout=nan, Session.call computes left = nan, which is never <= 0, and Condition.wait(nan)
        # returns at once: the handler thread spins at 100% CPU with no deadline until Pi answers (here after
        # 1.5 s; for a command Pi sits on, until the session ends).
        s = self.session()
        t0 = time.monotonic()
        c, _ = req(self.base, "/sessions/%s/command?timeout=nan" % s.id, "POST", {"type": "get_state"}, timeout=10)
        self.assertEqual(c, 400)
        self.assertLess(time.monotonic() - t0, 1.0)


@unittest.skipUnless(B.FIFO_CHANNEL, "FIFO sessions: run under Linux")
class ResumeAcrossRestart(unittest.TestCase):
    def test_an_event_stream_resumes_after_the_bridge_restarts(self):
        # Fixed (was a bug): a reattached Session starts its event seq at 0. The UI's EventSource reconnects on its own with
        # Last-Event-ID = the last id it saw (say 9), and the SSE handler then waits for seq > 9: the tab sees
        # nothing of the reattached session until nine more events have happened.
        tmp = tempfile.mkdtemp()
        state, log, ready = os.path.join(tmp, "state"), os.path.join(tmp, "pi.log"), os.path.join(tmp, "ready.json")
        cmd = pi_cmd("plain", log)
        script = (
            "import json, sys, time\n"
            "sys.path.insert(0, %r)\n"
            "import server as S\n"
            "app = S.App(%r, state_dir=%r, name='adv', cwd_root=%r)\n"
            "s = app.reg.create(%r, 'resumed')\n"
            "for _ in range(3):\n"
            "    s.call({'type': 'prompt', 'message': 'before'})\n"
            "while s.last_seq() < 9:\n"
            "    time.sleep(0.05)\n"
            "with open(%r, 'w') as f:\n"
            "    json.dump({'id': s.id, 'pid': s.pid, 'seq': s.last_seq()}, f)\n"
            "time.sleep(60)\n"
        ) % (os.path.dirname(HERE), cmd, state, tmp, tmp, ready)
        child = subprocess.Popen([sys.executable, "-B", "-c", script], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (child.kill(), child.wait(5)))
        self.assertTrue(wait_for(lambda: os.path.exists(ready), 10), "the first bridge did not start a session")
        time.sleep(0.1)
        with open(ready) as f:
            d = json.load(f)
        self.addCleanup(kill, d["pid"])
        child.kill()
        child.wait(5)

        app = S.App(cmd, state_dir=state, name="adv", cwd_root=tmp)
        self.addCleanup(app.reg.stop_all)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), S.make_handler(app))
        srv.daemon_threads = True
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = "http://127.0.0.1:%d" % srv.server_address[1]
        self.assertEqual(app.reg.get(d["id"]).info()["state"], "alive")

        r = urllib.request.Request(base + "/sessions/%s/events?since=0" % d["id"],
                                   headers={"Last-Event-ID": str(d["seq"])})
        resp = urllib.request.urlopen(r, timeout=4)
        self.addCleanup(resp.close)
        self.assertEqual(req(base, "/sessions/%s/command" % d["id"], "POST",
                             {"type": "prompt", "message": "after"})[0], 200)
        seen = []
        try:
            while not seen:
                line = resp.readline().decode()
                if line.startswith("data: "):
                    seen.append(json.loads(line[6:]))
        except (TimeoutError, socket.timeout):
            pass
        self.assertEqual([e.get("type") for e in seen][:1], ["agent_start"],
                         "the resumed stream delivered nothing of the reattached session")


if __name__ == "__main__":
    unittest.main()
