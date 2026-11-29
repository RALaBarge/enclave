#!/usr/bin/env python3
"""sbx-session-gate against a console that answers wrongly, slowly or not at all.

Linux only (AF_UNIX + grp). Run:  python3 -B -m unittest discover -s harness/gate
The gate runs as a real process, as in test_session_gate.py; the stand-in console here misbehaves on purpose.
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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
GATE = os.path.join(HERE, "session_gate.py")


class Console(BaseHTTPRequestHandler):
    answer = (200, {"profile": "session", "changed": False})
    delay = 0.0
    hits = 0

    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        Console.hits += 1
        time.sleep(Console.delay)
        code, body = Console.answer
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def lockdown(sock_path, timeout=10):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(sock_path)
    try:
        s.sendall(b"POST /lockdown HTTP/1.0\r\nHost: localhost\r\nContent-Length: 2\r\n\r\n{}")
        raw = b""
        while chunk := s.recv(65536):
            raw += chunk
    finally:
        s.close()
    head, _, body = raw.partition(b"\r\n\r\n")
    return int(head.split(b" ")[1]), json.loads(body or b"{}")


@unittest.skipIf(os.name == "nt", "AF_UNIX + grp: run this under Linux")
class HostileConsole(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.console = ThreadingHTTPServer(("127.0.0.1", 0), Console)
        cls.console.daemon_threads = True
        threading.Thread(target=cls.console.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.console.shutdown()
        cls.console.server_close()

    def setUp(self):
        Console.answer, Console.delay, Console.hits = (200, {"profile": "session", "changed": False}), 0.0, 0
        tmp = tempfile.mkdtemp()
        self.sock = os.path.join(tmp, "gate.sock")
        token = os.path.join(tmp, "tighten-token")
        with open(token, "w") as f:
            f.write("tok-adversarial\n")
        env = dict(os.environ, SBX_GATE_SOCKET=self.sock, SBX_GATE_TOKEN_FILE=token, SBX_GATE_TIMEOUT="1",
                   SBX_GATE_CONSOLE="http://127.0.0.1:%d" % self.console.server_address[1],
                   SBX_GATE_SOCKET_GROUP="nogroup-xyz",
                   # A proxy that refuses connections: the gate reaches the console only if it ignores these.
                   HTTP_PROXY="http://127.0.0.1:1", http_proxy="http://127.0.0.1:1", ALL_PROXY="http://127.0.0.1:1")
        self.proc = subprocess.Popen([sys.executable, "-B", GATE], env=env, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (self.proc.kill(), self.proc.wait(5)))
        deadline = time.time() + 5
        while not os.path.exists(self.sock):
            if time.time() > deadline:
                self.fail("the gate never made its socket")
            time.sleep(0.05)

    def test_the_real_answer_is_forwarded(self):
        self.assertEqual(lockdown(self.sock), (200, {"profile": "session", "changed": False}))

    def test_a_200_that_does_not_say_session_is_a_refusal(self):
        # Fixed (was a bug): the gate returns whatever JSON the console sends with a 200, and the bridge and the broker only look
        # at the status. A console answering 200 without "profile": "session" (another process on 127.0.0.1:8787
        # while the console is down, or a console bug) passes as a lockdown, and the session or net job goes ahead.
        for label, body in [("build", {"profile": "build", "changed": False}), ("empty", {}), ("a list", []),
                            ("null", None)]:
            with self.subTest(label):
                Console.answer = (200, body)
                code, _ = lockdown(self.sock)
                self.assertEqual(code, 502)

    def test_an_error_or_a_reply_of_an_odd_shape_is_a_502_never_a_dropped_connection(self):
        deep = b"[" * 10000 + b"]" * 10000
        for label, answer in [("500 with a list", (500, [])), ("500 with a string", (500, "err")),
                              ("500 with a non-string error", (500, {"error": {"a": 1}})),
                              ("200 nested past the decoder", (200, deep)), ("500 nested past the decoder", (500, deep)),
                              ("200 a huge body", (200, b'{"profile":"session","pad":"' + b"x" * 200000 + b'"}'))]:
            with self.subTest(label):
                Console.answer = answer
                code, body = lockdown(self.sock)                  # a dropped connection would raise here
                self.assertEqual(code, 502, body)
                self.assertNotIn("tok-adversarial", json.dumps(body))
        Console.answer = (200, {"profile": "session", "changed": False})
        self.assertEqual(lockdown(self.sock)[0], 200)             # and the gate is still serving

    def test_a_200_that_is_not_json_is_a_refusal(self):
        Console.answer = (200, b"<html>ok</html>")
        code, body = lockdown(self.sock)
        self.assertEqual(code, 502)
        self.assertNotIn("tok-adversarial", json.dumps(body))

    def test_a_console_that_hangs_is_a_refusal_within_the_timeout_and_the_gate_keeps_serving(self):
        Console.delay = 3.0
        t0 = time.monotonic()
        code, body = lockdown(self.sock)
        self.assertEqual(code, 502)
        self.assertLess(time.monotonic() - t0, 2.5)
        self.assertIn("timed out", body["error"])
        Console.delay = 0.0
        self.assertEqual(lockdown(self.sock)[0], 200)

    def test_every_caller_gets_a_lockdown_of_its_own(self):
        self.assertEqual(lockdown(self.sock)[0], 200)
        Console.delay = 0.2
        results = []
        threads = [threading.Thread(target=lambda: results.append(lockdown(self.sock))) for _ in range(6)]
        [t.start() for t in threads]
        [t.join(10) for t in threads]
        self.assertEqual([c for c, _ in results], [200] * 6)
        self.assertEqual(Console.hits, 7)              # each one reached the console: never an earlier answer reused


if __name__ == "__main__":
    unittest.main()
