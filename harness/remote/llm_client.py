#!/usr/bin/env python3
"""Tiny tool-calling loop: a local OpenAI-compatible server (llama-server) uses the desk-remote tools.

  python llm_client.py "list the files in the workspace"
  python llm_client.py --list            # show the tools as the model sees them

Stdlib only. llama-server must run with --jinja so the model's tool-call template is used.
"""
import argparse, json, sys, urllib.request

def http(url, body=None, timeout=300):
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(),
                                 headers={"content-type": "application/json"})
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
    a = argparse.ArgumentParser()
    a.add_argument("prompt", nargs="?")
    a.add_argument("--desk", default="http://100.95.249.61:8081")
    a.add_argument("--llm", default="http://127.0.0.1:8080")
    a.add_argument("--list", action="store_true")
    a.add_argument("--max-steps", type=int, default=12)
    a = a.parse_args()
    spec = tools(a.desk)
    if a.list or not a.prompt:
        print(json.dumps(spec, indent=1)); return
    msgs = [{"role": "user", "content": a.prompt}]
    for _ in range(a.max_steps):
        m = http(a.llm + "/v1/chat/completions", {"messages": msgs, "tools": spec})["choices"][0]["message"]
        msgs.append(m)
        if not m.get("tool_calls"):
            print(m.get("content", "")); return
        for c in m["tool_calls"]:
            f = c["function"]
            args = json.loads(f["arguments"]) if isinstance(f["arguments"], str) else f["arguments"]
            print(f"> {f['name']}({json.dumps(args)[:120]})", file=sys.stderr)
            msgs.append({"role": "tool", "tool_call_id": c["id"], "content": run(a.desk, f["name"], args)})
    print("stopped: max steps", file=sys.stderr)

if __name__ == "__main__":
    main()
