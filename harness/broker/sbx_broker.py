#!/usr/bin/env python3
"""sbx-broker: runs on the trusted harness box.

Accepts {"tool", "caller", "input", "files", "job_id", "attempt", "ts", "mac"}
on a unix socket from the *-sbx stub tools, checks the caller and the desk's
HMAC over caller/job/attempt/time, runs the matching tool on the sandbox box
over SSH (harness initiates, sandbox never connects back), and returns the
tool's JSON stdout. The reply goes out before the post-job reset, with the
serial lane held until the reset ends.

The socket is the point: every stub runs with no network at all (network:false
in its contract) and the desk binds this one socket into the job's sandbox, so
the stub's only route out is a tool call that the desk has already validated.
A loopback TCP listener would instead have meant giving each stub the host
network namespace, which is the whole core's internet.

Stdlib only. One job at a time (the sandbox is destroyed/reset per run).
Callers wait in a bounded FIFO lane (SBX_QUEUE_MAX, SBX_QUEUE_WAIT_S); GET
/status reports that lane.

Nothing the sandbox sends back is logged except size, hash, and exit status.
Sandbox stderr is discarded; error responses never contain sandbox text.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import socket
import socketserver
import stat
import subprocess
import sys
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_here = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.environ.get("SBX_COMMON", _here), os.path.join(_here, "..", "..", "common")]
import toollist  # noqa: E402

TOOLLIST = os.environ.get("SBX_TOOLLIST", "/etc/sbx/tools.list")
SOCKET_PATH = os.environ.get("SBX_SOCKET", "/run/sbx/broker.sock")  # "" = no unix listener
SOCKET_MODE = int(os.environ.get("SBX_SOCKET_MODE", "0660"), 8)
SOCKET_GROUP = os.environ.get("SBX_SOCKET_GROUP", "sbxdesk")  # the desk's account is in this group
LISTEN = os.environ.get("SBX_LISTEN", "")           # "" = no TCP listener (the default)
PORT = int(os.environ.get("SBX_BROKER_PORT", "8099"))
SBX_HOST = os.environ["SBX_HOST"]                      # e.g. 10.77.0.2
SBX_USER = os.environ.get("SBX_USER", "sbx")
SBX_PORT = os.environ.get("SBX_PORT", "22")
SBX_KEY = os.environ["SBX_KEY"]                        # private key path
SBX_KNOWN_HOSTS = os.environ.get("SBX_KNOWN_HOSTS", "/etc/sbx/known_hosts")
MAX_REQ = int(os.environ.get("SBX_MAX_REQ", str(1 << 20)))     # 1 MiB in
MAX_OUT = int(os.environ.get("SBX_MAX_OUT", str(1 << 20)))     # 1 MiB out
MAX_TIMEOUT = int(os.environ.get("SBX_MAX_TIMEOUT", "120"))
# Run after every job to destroy/reset the sandbox (e.g. revert snapshot,
# reboot + wait). Empty = no reset. The sandbox is unusable until it returns.
RESET_CMD = os.environ.get("SBX_RESET_CMD", "")
# The console's switch for the routine reset (its own directory; it never writes broker.env). Present = skip the reset
# after a job, logged every time. It never skips the retry of a reset that failed: that box is in an unknown state.
RESET_OFF = os.environ.get("SBX_RESET_OFF", "/etc/sbxfw/reset-off")
# One sandbox lane: callers that arrive while a job runs wait in arrival
# order, but only while fewer than QUEUE_MAX are already waiting and only for
# QUEUE_WAIT_S seconds. Passing either bound answers 503 lane_busy.
QUEUE_MAX = max(0, int(os.environ.get("SBX_QUEUE_MAX", "4")))
# The wait covers the previous job's reset (the reply goes out before it): a full-mode reboot takes up to 240 s.
QUEUE_WAIT_S = max(0.0, float(os.environ.get("SBX_QUEUE_WAIT_S", "300")))

# The desk (agent-desk -job-key) signs every job it starts; the broker checks the
# signature. The key lives where only the broker and the desk's group can read it.
JOB_KEY_PATH = os.environ.get("SBX_JOB_KEY", "/run/sbx/job.key")
JOB_KEY_GROUP = os.environ.get("SBX_JOB_KEY_GROUP", SOCKET_GROUP)
TOKEN_MAX_AGE_S = int(os.environ.get("SBX_TOKEN_MAX_AGE_S", "300"))
TOKEN_REMEMBER = 4096          # used (job, attempt) pairs kept to refuse a replay
# Before every `net` job the broker has sbx-session-gate force the `session` firewall profile, with the lane held, so a
# build window opened while an agent turn is running never covers that turn's network tools (the bridge's lockdown
# runs per input, not per tool call). An unreachable or failing gate refuses the job. "" turns it off (tests, and a
# core with no console).
GATE_SOCKET = os.environ.get("SBX_GATE_SOCKET", "/run/sbx-gate/gate.sock")
GATE_TIMEOUT_S = float(os.environ.get("SBX_GATE_TIMEOUT_S", "15"))

TOOL_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
JOB_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
FILE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
# sbx-run exit code -> reason (sandbox stderr text is never trusted or kept)
REASONS = {2: "bad_request", 3: "unknown_tool", 4: "stdout_too_big", 5: "tool_failed",
           6: "stdout_not_json", 7: "bwrap_failed", 8: "killed_by_signal",
           9: "sandbox_timeout", 10: "bad_output_files", 11: "request_too_big", 255: "ssh_failed",
           # the codes a tool picks for a failure it understood (sbx-run forwards 20-29 as they are)
           20: "gate_unauthorized", 21: "gate_refused", 22: "gate_bad_request", 23: "gate_failed",
           24: "gate_unreachable"}
# The codes the broker itself answers with, besides a job's REASONS: refusals before a job runs, and queue states.
# The stub has words for every one of these and every REASONS value (harness/stub/test_stub.py runs it for each).
REFUSALS = ("not_found", "bad_size", "caller_mismatch", "job_key_error", "bad_token", "token_store_full",
            "token_replayed", "toollist_error", "lane_busy", "sandbox_not_reset", "lockdown_failed", "bad_envelope")
# Worth a human looking at: the sandbox layer itself misbehaved, or the tool died on a signal.
ALERT = {"bwrap_failed", "killed_by_signal", "ssh_failed", "bad_envelope"}


def job_token_message(caller, job_id, attempt, ts):
    """The byte string the desk MACs (cmd/agent-desk/jobtoken.go, jobTokenMessage)."""
    return f"{caller}\n{job_id}\n{attempt}\n{ts}".encode()


def job_token_mac(key, caller, job_id, attempt, ts):
    return hmac.new(key, job_token_message(caller, job_id, attempt, ts), hashlib.sha256).hexdigest()


def read_job_key(path=None):
    """The shared key, or None if it is missing or too short to be a secret."""
    try:
        with open(path or JOB_KEY_PATH, "rb") as f:
            key = f.read().strip()
    except OSError:
        return None
    return key if len(key) >= 16 else None


def ensure_job_key(path=None, group=None):
    """Create the key if it is not there; never replace one that is.

    Kept across a broker restart so a desk that already holds it keeps working;
    on /run (tmpfs) it is new after every boot. 0640 in the desk's group: the
    desk reads it per job, the sandbox never has it bound in.
    """
    path = path or JOB_KEY_PATH
    if read_job_key(path) is not None:
        return
    key = os.urandom(32).hex().encode()
    tmp = f"{path}.new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o640)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(key + b"\n")
        grp_name = JOB_KEY_GROUP if group is None else group
        if grp_name:
            import grp  # Unix-only
            try:
                os.chown(tmp, -1, grp.getgrnam(grp_name).gr_gid)
            except KeyError:
                log(f"WARN: job key group {grp_name} does not exist; the key keeps the broker's own group")
        os.chmod(tmp, 0o640)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class UsedTokens:
    """(job, attempt) pairs already presented, for as long as a token is valid."""

    def __init__(self, limit=TOKEN_REMEMBER):
        self.limit = limit
        self._seen = {}
        self._lock = threading.Lock()

    def claim(self, job_id, attempt, ts, now):
        """True the first time; False for a replay; None when the store is full of still-valid tokens.

        Only entries older than the token's own lifetime are forgotten. Dropping a live one to make room would
        make that token replayable, so a full store refuses the new job instead (fail closed).
        """
        with self._lock:
            horizon = now - TOKEN_MAX_AGE_S
            for k in [k for k, t in self._seen.items() if t < horizon]:
                del self._seen[k]
            k = (job_id, attempt)
            if k in self._seen:
                return False
            if len(self._seen) >= self.limit:
                return None
            self._seen[k] = ts
            return True


used_tokens = UsedTokens()


def _utc_stamp(when=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


class LaneFull(Exception):
    """The wait queue is at SBX_QUEUE_MAX; this caller was not admitted."""

    def __init__(self, queued, depth_max):
        self.queued = queued
        self.depth_max = depth_max
        super().__init__(f"lane busy: {queued} queued (max {depth_max})")


class LaneTimeout(Exception):
    """The caller waited SBX_QUEUE_WAIT_S and was not served."""

    def __init__(self, queued, depth_max, wait_s):
        self.queued = queued
        self.depth_max = depth_max
        self.wait_s = wait_s
        super().__init__(f"lane busy: waited {wait_s:g}s ({queued} queued)")


class SandboxNotReset(Exception):
    """The previous reset failed and this call's retry did not fix it."""


class LockdownFailed(Exception):
    """The session gate could not force the session profile before a net job."""


class ToolStale(Exception):
    """The tool entry changed or vanished while the job queued; nothing ran on the sandbox."""

    def __init__(self, code, error):
        self.code = code
        self.error = error
        super().__init__(error)


def gate_lockdown(path=None, timeout=None):
    """POST /lockdown to sbx-session-gate over its unix socket; raises LockdownFailed unless it answers 200."""
    path = GATE_SOCKET if path is None else path
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(GATE_TIMEOUT_S if timeout is None else timeout)
    try:
        s.connect(path)
        s.sendall(b"POST /lockdown HTTP/1.0\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                  b"Content-Length: 2\r\n\r\n{}")
        raw = b""
        while len(raw) < 65536:
            chunk = s.recv(4096)
            if not chunk:
                break
            raw += chunk
    except OSError as e:
        raise LockdownFailed(f"gate unreachable ({type(e).__name__})")
    finally:
        s.close()
    status = raw.split(b"\r\n", 1)[0].split()
    if len(status) < 2 or status[1] != b"200":
        raise LockdownFailed("gate answered " + (status[1].decode("ascii", "replace")[:3] if len(status) > 1 else "nothing"))


class SerialLane:
    """One job at a time, with a bounded FIFO wait queue.

    The lane stays held for the whole job, including any reset the job runs,
    so the next job never starts on a sandbox in an unknown state. Callers are
    served in arrival order; one is refused when depth_max callers are already
    waiting, or when wait_s passes before it is served.
    """

    def __init__(self, depth_max, wait_s):
        self.depth_max = max(0, int(depth_max))
        self.wait_s = max(0.0, float(wait_s))
        self._cv = threading.Condition()
        self._tickets = deque()
        self._busy = False
        self._last = None

    def status(self):
        with self._cv:
            return {"busy": self._busy, "queued": len(self._tickets),
                    "depth_max": self.depth_max,
                    "last": dict(self._last) if self._last else None,
                    "lane": "serial"}

    def run(self, tool, job):
        """Run job() alone and return its status.

        job() is called only when the lane is held, so anything it does
        (including a reset) happens before the next caller can start. If it
        raises SandboxNotReset, no job record is written: nothing ran.
        """
        ticket = object()
        with self._cv:
            if self._busy or self._tickets:
                if len(self._tickets) >= self.depth_max:
                    raise LaneFull(len(self._tickets), self.depth_max)
                if self.wait_s <= 0:
                    raise LaneTimeout(len(self._tickets), self.depth_max, self.wait_s)
                self._tickets.append(ticket)
                deadline = time.monotonic() + self.wait_s
                while ticket in self._tickets:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        self._tickets.remove(ticket)
                        raise LaneTimeout(len(self._tickets), self.depth_max, self.wait_s)
                    self._cv.wait(remaining)
            self._busy = True
            started = time.time()
        try:
            status = job()
        except (SandboxNotReset, LockdownFailed, ToolStale):   # nothing ran on the sandbox
            self._handoff()
            raise
        except BaseException:
            self._finish(tool, "error", started)
            raise
        self._finish(tool, status if isinstance(status, str) else "error", started)
        return status

    def _finish(self, tool, status, started):
        with self._cv:
            self._last = {"tool": tool, "status": status,
                          "dur_s": round(time.time() - started, 3),
                          "started_at": _utc_stamp(started)}
            self._handoff_locked()

    def _handoff(self):
        with self._cv:
            self._handoff_locked()

    def _handoff_locked(self):
        if self._tickets:
            self._tickets.popleft()  # hand the lane to the oldest waiter
            self._busy = True
            self._cv.notify_all()
        else:
            self._busy = False


lane = SerialLane(QUEUE_MAX, QUEUE_WAIT_S)

# What the last reset did. A failed reset means the sandbox is in an unknown
# state, so the next job is refused until a reset succeeds. "at" is null until
# a reset has run. The lane is held whenever this is written.
_reset_lock = threading.Lock()
_reset_state = {"ok": True, "rc": 0, "at": None}


def reset_status():
    with _reset_lock:
        return dict(_reset_state)


def _record_reset(ok, rc):
    with _reset_lock:
        _reset_state["ok"] = bool(ok)
        _reset_state["rc"] = int(rc)
        _reset_state["at"] = _utc_stamp()


def broker_status():
    doc = lane.status()
    doc["reset"] = reset_status()
    return doc


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, file=sys.stderr, flush=True)


def ssh_cmd():
    return [
        "ssh", "-T", "-i", SBX_KEY,
        "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
        "-o", "ForwardAgent=no", "-o", "ForwardX11=no", "-o", "RequestTTY=no",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={SBX_KNOWN_HOSTS}",
        "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=5", "-p", SBX_PORT,
        f"{SBX_USER}@{SBX_HOST}",
    ]  # no remote command: the sandbox forces /opt/sbx/sbx-run


def run_on_sbx(request, wall_timeout):
    """Returns (status, body_bytes). status: 'ok' | 'fail' | 'timeout' | 'toobig' | 'badjson'."""
    p = subprocess.Popen(ssh_cmd(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL)
    buf = bytearray()
    overflow = threading.Event()

    def reader():
        while True:
            chunk = p.stdout.read(65536)
            if not chunk:
                return
            buf.extend(chunk)
            if len(buf) > MAX_OUT:
                overflow.set()
                p.kill()
                return

    t = threading.Thread(target=reader, daemon=True)
    t.start()

    def feed():
        # Off the handler thread: a request over the pipe buffer (64 KiB) to a stalled ssh would block this write for good,
        # past wall_timeout, with the serial lane held.
        try:
            p.stdin.write(json.dumps(request).encode())
        except OSError:
            pass
        finally:
            try:
                p.stdin.close()
            except OSError:
                pass

    threading.Thread(target=feed, daemon=True).start()
    try:
        p.wait(timeout=wall_timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
        t.join(1)
        return "timeout", b""
    t.join(2)
    if overflow.is_set():
        return "toobig", b""
    if p.returncode != 0:
        return REASONS.get(p.returncode, f"rc{p.returncode}"), b""
    if not valid_envelope(bytes(buf)):
        return "bad_envelope", b""
    return "ok", bytes(buf)


def valid_envelope(raw):
    """{"output": <any JSON>, "files": {name: base64}} and nothing else."""
    try:
        doc = json.loads(raw)
        files = doc["files"]
        if set(doc) != {"output", "files"} or not isinstance(files, dict) or len(files) > 16:
            return False
        for name, b64 in files.items():
            if not FILE_RE.fullmatch(name):
                return False
            base64.b64decode(b64, validate=True)
        return True
    except (ValueError, KeyError, TypeError, RecursionError):   # RecursionError: deeply nested JSON from the sandbox
        return False


def _run_reset():
    """Run the configured reset once; returns its exit status."""
    return subprocess.run(RESET_CMD, shell=True, timeout=300).returncode


def reset_sbx(routine=True):
    """Reset the sandbox and record whether it is safe for the next job.

    Returns True when there is nothing to reset (no reset command, where each job
    already gets a fresh bwrap) or when the command exits 0. A non-zero exit,
    timeout or failure to start is recorded; the next job is then refused
    until a reset succeeds. Called only while the lane is held.

    routine is the reset after a job; the console's switch may skip that one.
    The retry of a failed reset (ensure_reset) is never routine.
    """
    if not RESET_CMD:
        return True
    if routine and os.path.exists(RESET_OFF) and reset_status()["ok"]:
        log("reset skipped: switched off in the console; the next job reuses this sandbox")
        return True
    try:
        rc = _run_reset()
        ok = rc == 0
        log(f"reset rc={rc}")
    except subprocess.TimeoutExpired:
        rc, ok = -1, False
        log("reset timed out")
    except Exception as e:
        rc, ok = -1, False
        log(f"reset could not run: {e}")
    _record_reset(ok, rc)
    return ok


def ensure_reset():
    """Called with the lane held: retry a failed reset once before the job."""
    if reset_status()["ok"]:
        return True
    return reset_sbx(routine=False)


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):  # silence default access log
        pass

    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code, why):
        self._send(code, json.dumps({"error": why}).encode())

    def _lane_busy(self, reason, exc, wait_s=None):
        body = {"error": "lane_busy", "reason": reason, "lane": "serial",
                "busy": True, "queued": exc.queued, "depth_max": exc.depth_max}
        if wait_s is not None:
            body["wait_s"] = wait_s
        self._send(503, json.dumps(body).encode())

    def do_GET(self):
        if self.path != "/status":
            return self._err(404, "not_found")
        self._send(200, json.dumps(broker_status()).encode())

    def do_POST(self):
        if self.path != "/run":
            return self._err(404, "not_found")
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self._err(400, "bad_request")
        if n <= 0 or n > MAX_REQ:
            return self._err(413, "bad_size")
        try:
            req = json.loads(self.rfile.read(n))
            if not isinstance(req, dict):
                raise ValueError
            tool = req["tool"]
            if not isinstance(tool, str) or not TOOL_RE.fullmatch(tool):
                raise ValueError
            caller = req["caller"]
            if not isinstance(caller, str) or not TOOL_RE.fullmatch(caller):
                raise ValueError
            job_id, attempt, ts, mac = req["job_id"], req["attempt"], req["ts"], req["mac"]
            if (not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id)
                    or type(attempt) is not int or type(ts) is not int
                    or not isinstance(mac, str) or not re.fullmatch(r"[0-9a-f]{64}", mac)):
                raise ValueError
            inp = req.get("input", {})
            files = req.get("files", {})
            if not isinstance(files, dict) or len(files) > 16 or not all(
                    FILE_RE.fullmatch(k) and isinstance(v, str) for k, v in files.items()):
                raise ValueError
        except (ValueError, KeyError, RecursionError):
            return self._err(400, "bad_request")

        # Every stub names the contract it runs under (the desk sets DESKBOX_TOOL
        # to "<tool>-sbx") and may ask for the tool of that name, nothing else.
        # This is a declaration, not authentication: a job that holds the socket
        # can write any caller. It makes the wrong-tool case (a stub copied from
        # another, a changed name, a net tool asked for by a non-net stub) a hard
        # error instead of a quiet success, and it is the field a desk-issued
        # per-job token would later be checked against.
        if caller != tool + "-sbx":
            # A stub asking for a tool that is not its own is the "someone
            # changed a stub" signal; a refusal nobody sees waits to regress.
            # Both names matched TOOL_RE above, so they are safe to log.
            log(f"ALERT caller_mismatch tool={tool} caller={caller}")
            return self._err(403, "caller_mismatch")

        # The desk's signature over (caller, job, attempt, time): what makes the
        # caller above something a job was given instead of something it wrote.
        key = read_job_key()
        if key is None:
            log("ALERT job key missing or too short; refusing every request")
            return self._err(500, "job_key_error")
        now = time.time()
        if (not hmac.compare_digest(mac, job_token_mac(key, caller, job_id, attempt, ts))
                or abs(now - ts) > TOKEN_MAX_AGE_S):
            log(f"ALERT bad_token tool={tool} caller={caller}")
            return self._err(403, "bad_token")
        claimed = used_tokens.claim(job_id, attempt, ts, now)
        if claimed is None:
            log(f"ALERT token_store_full tool={tool} caller={caller}")
            return self._err(503, "token_store_full")
        if not claimed:
            log(f"ALERT token_replayed tool={tool} caller={caller} job={job_id}")
            return self._err(403, "token_replayed")

        try:
            entry = toollist.load(TOOLLIST).get(tool)  # re-read: edits apply without restart
        except (OSError, ValueError):
            return self._err(500, "toollist_error")
        if entry is None:
            return self._err(403, "unknown_tool")
        timeout = min(entry["timeout_s"], MAX_TIMEOUT)
        network = bool(entry["network"])

        enqueued = time.time()
        out = {}
        job_started = []

        def job():
            job_started.append(time.time())
            if not ensure_reset():  # the previous reset failed: heal or refuse
                raise SandboxNotReset()
            try:
                fresh = toollist.load(TOOLLIST).get(tool)
            except (OSError, ValueError):
                raise ToolStale(500, "toollist_error")
            if fresh is None:
                raise ToolStale(403, "unknown_tool")
            if bool(fresh["network"]) != network or fresh["timeout_s"] != entry["timeout_s"]:
                raise ToolStale(403, "tool_changed")
            if network and GATE_SOCKET:
                gate_lockdown()     # raises LockdownFailed: the job never reaches the sandbox
            try:
                out["status"], out["body"] = run_on_sbx(
                    {"tool": tool, "input": inp, "files": files, "timeout_s": timeout},
                    wall_timeout=timeout + 15)
            except BaseException:
                reset_sbx()
                raise
            # Answer first, then reset with the lane still held: the caller is not kept waiting for a reboot, and the
            # next job still cannot start on a sandbox this one used. A failed reset is recorded and gates that job.
            try:
                self._reply(tool, network, out, enqueued, job_started[0])
            finally:
                if not entry["keep"]:   # `keep`: the tool ran no code it was handed (read, grep, ...); no reboot after it
                    reset_sbx()
            return out["status"]

        try:
            lane.run(tool, job)
        except SandboxNotReset:
            reset = reset_status()
            log(f"SANDBOX NOT RESET tool={tool} rc={reset['rc']} at={reset['at']}")
            return self._send(503, json.dumps(
                {"error": "sandbox_not_reset", "reset": reset}).encode())
        except LockdownFailed as e:
            log(f"ALERT lockdown_failed tool={tool} ({e}); net job refused")
            return self._err(503, "lockdown_failed")
        except ToolStale as e:
            log(f"ALERT tool_stale tool={tool} ({e.error})")
            return self._err(e.code, e.error)
        except LaneFull as q:
            log(f"QUEUE FULL tool={tool} queued={q.queued} depth_max={q.depth_max}")
            return self._lane_busy("queue_full", q)
        except LaneTimeout as q:
            log(f"QUEUE TIMEOUT tool={tool} queued={q.queued} depth_max={q.depth_max} wait_s={q.wait_s:g}")
            return self._lane_busy("queue_timeout", q, q.wait_s)

    def _reply(self, tool, network, out, enqueued, started):
        status, body = out["status"], out.get("body", b"")
        log(f"{'ALERT ' if status in ALERT else ''}tool={tool} net={int(network)} status={status} bytes={len(body)} "
            f"sha256={hashlib.sha256(body).hexdigest()[:16]} "
            f"dur={time.time() - enqueued:.1f}s wait={started - enqueued:.1f}s")
        try:
            if status == "ok":
                self._send(200, body)
            else:
                self._err(502, status)
            self.wfile.flush()
        except OSError:                 # the caller went away; the reset still has to run
            log(f"reply to a gone caller dropped tool={tool}")


# Only constructed on Linux. The fallback base lets this module be imported on
# a test host without AF_UNIX, where the queue and reset logic are tested
# without ever opening a socket.
_UnixBase = getattr(socketserver, "ThreadingUnixStreamServer",
                    socketserver.ThreadingTCPServer)


class UnixHTTPServer(_UnixBase):
    """A unix socket in front of the same handler.

    A unix socket has no peer address, so give the handler a stand-in for the
    one BaseHTTPRequestHandler expects to find on self.client_address.
    """

    daemon_threads = True

    def get_request(self):
        conn, _ = super().get_request()
        return conn, ("", 0)


def open_socket(path):
    """Bind path, replacing a socket left behind by a dead broker.

    Only a socket is reclaimed, and only after a connect attempt fails: a
    second broker that unlinked a live socket would leave the first serving an
    unlinked inode, which looks like "the broker is up" and behaves like
    nothing is listening. If something that is not a socket sits at that path,
    refuse rather than delete a file the operator did not mean to lose.
    """
    import grp  # Unix-only; kept out of the module import so tests can load it
    if os.path.exists(path):
        mode = os.lstat(path).st_mode
        if not stat.S_ISSOCK(mode):
            raise SystemExit(f"refusing to start: {path} exists and is not a socket")
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(1.0)
            probe.connect(path)
        except ConnectionRefusedError:
            os.unlink(path)  # nobody listening: stale
        except OSError as e:
            raise SystemExit(f"refusing to start: cannot tell whether {path} is live ({e})")
        else:
            raise SystemExit(f"refusing to start: another broker is listening on {path}")
        finally:
            probe.close()
    srv = UnixHTTPServer(path, H)
    # The socket is the gate: mode 0660 and only the desk's group, so a
    # process that is not the desk cannot submit a job here. chgrp needs the
    # broker to be a member of SOCKET_GROUP (SupplementaryGroups=sbxdesk in
    # the unit) — chowning to a group it does not belong to is not permitted.
    if SOCKET_GROUP:
        try:
            gid = grp.getgrnam(SOCKET_GROUP).gr_gid
            os.chown(path, -1, gid)
        except KeyError:
            log(f"WARN: socket group {SOCKET_GROUP} does not exist; leaving the socket at the broker's own group")
    os.chmod(path, SOCKET_MODE)
    return srv


if __name__ == "__main__":
    ensure_job_key()
    servers = []
    if SOCKET_PATH:
        servers.append((f"unix {SOCKET_PATH} (mode {SOCKET_MODE:04o})", open_socket(SOCKET_PATH)))
    if LISTEN:
        servers.append((f"tcp {LISTEN}:{PORT}", ThreadingHTTPServer((LISTEN, PORT), H)))
    if not servers:
        raise SystemExit("refusing to start: neither SBX_SOCKET nor SBX_LISTEN is set")

    log(f"sbx-broker -> {SBX_USER}@{SBX_HOST} using {', '.join(name for name, _ in servers)}")
    for _, srv in servers[1:]:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    servers[0][1].serve_forever()
