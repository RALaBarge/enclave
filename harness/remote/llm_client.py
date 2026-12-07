#!/usr/bin/env python3
"""Tiny tool-calling loop: a local OpenAI-compatible server (llama-server) uses the desk-remote tools.

  python llm_client.py "list the files in the workspace"
  python llm_client.py --list            # show the tools as the model sees them

Stdlib only. llama-server must run with --jinja so the model's tool-call template is used.
"""
import argparse, json, os, sys, time, urllib.request

def http(url, body=None, timeout=600, key=None):
    headers = {"content-type": "application/json"}
    if key:
        headers["authorization"] = "Bearer " + key
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)

def tools(desk):
    names = [t["name"] for t in http(desk + "/tools")]
    out = []
    for n in names:
        c = http(f"{desk}/tools/{n}")
        out.append({"type": "function", "function": {"name": n.replace("-", "_"),
                    "description": c["summary"], "parameters": c["input"]}})
    return out

def run(desk, name, args):
    tool = name.replace("_", "-")
    job = http(f"{desk}/tools/{tool}", {"input": args})
    while job.get("status") in ("queued", "running"):
        job = http(f"{desk}/jobs/{job['id']}/wait")
    return json.dumps(job.get("result") if job.get("status") == "done" else job)

def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")      # a Windows console cannot print every character a model writes
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    a = argparse.ArgumentParser()
    a.add_argument("prompt", nargs="?")
    a.add_argument("--desk", default="http://100.95.249.61:8081")
    a.add_argument("--llm", default="http://127.0.0.1:8080")
    a.add_argument("--list", action="store_true")
    a.add_argument("--max-steps", type=int, default=12)
    a.add_argument("--model", default=None, help="model id to send (hosted servers need one)")
    a.add_argument("--key-env", default=None, help="name of an environment variable holding the API key")
    a.add_argument("--system", default=None, help="system message")
    a = a.parse_args()
    for f in ("prompt", "system"):       # "@path" reads the text from a file
        v = getattr(a, f)
        if v and v.startswith("@"):
            setattr(a, f, open(v[1:], encoding="utf-8").read())
    spec = tools(a.desk)
    if a.list or not a.prompt:
        print(json.dumps(spec, indent=1)); return
    key = os.environ.get(a.key_env) if a.key_env else None
    if a.key_env and not key:
        sys.exit(f"{a.key_env} is not set")
    msgs = ([{"role": "system", "content": a.system}] if a.system else []) + [{"role": "user", "content": a.prompt}]
    t0, turns, calls, tin, tout = time.time(), 0, 0, 0, 0
    def summary():
        print(f"[{turns} model turns, {calls} tool calls, {time.time() - t0:.0f}s, {tin} tokens in, {tout} out]", file=sys.stderr)
    for _ in range(a.max_steps):
        body = {"messages": msgs, "tools": spec}
        if a.model:
            body["model"] = a.model
        r = http(a.llm + "/chat/completions" if a.llm.rstrip("/").endswith("/v1") else a.llm + "/v1/chat/completions", body, key=key)
        turns += 1
        tin += (r.get("usage") or {}).get("prompt_tokens", 0)
        tout += (r.get("usage") or {}).get("completion_tokens", 0)
        m = r["choices"][0]["message"]
        msgs.append(m)
        if not m.get("tool_calls"):
            print(m.get("content", "")); return summary()
        for c in m["tool_calls"]:
            calls += 1
            f = c["function"]
            args = json.loads(f["arguments"]) if isinstance(f["arguments"], str) else f["arguments"]
            print(f"> {f['name']}({json.dumps(args)[:120]})", file=sys.stderr)
            msgs.append({"role": "tool", "tool_call_id": c["id"], "content": run(a.desk, f["name"], args)})
    print("stopped: max steps", file=sys.stderr); summary()

if __name__ == "__main__":
    main()
