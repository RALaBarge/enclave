"""A stand-in for `pi --mode rpc` that misbehaves on purpose, for test_bridge_adversarial.py.

    hostile_pi.py MODE LOG

Every command line it receives is appended to LOG (one JSON line each), so a test can tell what reached "Pi".
The bridge filters Pi's environment, so the mode comes in argv. A `prompt` answers its response and then emits
what MODE says:

    plain     agent_start, message_update, agent_settled (like fake_pi.py)
    deep      a message_update whose payload nests 20000 levels, then agent_settled
    garbage   invalid UTF-8, a JSON array, a JSON string, a broken object, then agent_settled
    trickle   every byte of every line written and flushed on its own, with a 4-byte UTF-8 character in the text
    bigline   one 300000-byte line, then agent_settled (the test shrinks the bridge's MAX_LINE below that)
    cutoff    half of a line, no newline, then exit 0

get_state answers {"n": <how many get_states so far>, "tag": <the command's tag>}; the first one waits
`late` seconds when MODE is `late`. get_session_stats is never answered (a command Pi sits on).
"""
import json
import sys
import time

mode, log = sys.argv[1], sys.argv[2]
out = sys.stdout.buffer


def emit(raw: bytes) -> None:
    if mode == "trickle":
        for i in range(len(raw)):
            out.write(raw[i:i + 1])
            out.flush()
    else:
        out.write(raw)
        out.flush()


def send(obj) -> None:
    emit(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")


states = 0
for line in sys.stdin.buffer:
    cmd = json.loads(line)
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(cmd) + "\n")
    t, cid = cmd.get("type"), cmd.get("id")
    if t == "get_state":
        states += 1
        if mode == "late" and states == 1:
            time.sleep(float(sys.argv[3]) if len(sys.argv) > 3 else 1.5)
        send({"type": "response", "id": cid, "command": t, "success": True,
              "data": {"n": states, "tag": cmd.get("tag")}})
    elif t == "get_session_stats":
        pass
    elif t == "prompt":
        send({"type": "response", "id": cid, "command": t, "success": True})
        if mode == "cutoff":
            emit(b'{"type":"message_update","text":"half a li')
            sys.exit(0)
        send({"type": "agent_start"})
        if mode == "deep":
            depth = 20000
            emit(b'{"type":"message_update","args":' + b"[" * depth + b"]" * depth + b"}\n")
        elif mode == "garbage":
            emit(b'\xff\xfe not utf-8\n["an", "array"]\n"a string"\n{"type": "broken"\n')
        elif mode == "bigline":
            emit(b'{"type":"message_update","text":"' + b"x" * 300000 + b'"}\n')
        else:
            send({"type": "message_update", "text": "echo: " + cmd.get("message", "") + " \U0001F600"})
        send({"type": "agent_settled"})
    else:
        send({"type": "response", "id": cid, "command": t, "success": False, "error": "unknown " + str(t)})
