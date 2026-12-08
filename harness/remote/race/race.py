#!/usr/bin/env python3
"""race: give one task to several hosted models with several prompting methods and score the code each one writes.

  OPENROUTER_API_KEY=... python3 race.py task_calc --models a/x b/y --samples 3 --out results.json

Methods (one model call or a short loop each):
  spec      the spec only
  tests     the spec and the visible test table
  repair    like tests, then up to 3 rounds where the visible failures are sent back
  best3     the best of the 3 repair samples, chosen by the visible score only (derived, no extra calls)
Candidates run on the sandbox box (no network) through desk-remote, in their own folders; the hidden tests never
leave the box and are never sent to a model. The key is read from the environment and never printed or stored.
"""
import argparse, base64, collections, concurrent.futures as cf, json, os, re, sys, time, threading
import urllib.error, urllib.request

OR = "https://openrouter.ai/api/v1/chat/completions"
DESK = "http://100.95.249.61:8081"
BOX = "/deskbox/work/race"
KEY = os.environ.get("OPENROUTER_API_KEY", "")
HERE = os.path.dirname(os.path.abspath(__file__))
log_lock = threading.Lock()


def log(*a):
    with log_lock:
        print(time.strftime("%H:%M:%S"), *a, file=sys.stderr, flush=True)


def http_json(url, body=None, headers=None, timeout=900):
    h = {"content-type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=None if body is None else json.dumps(body).encode(), headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def call_model(model, messages, temperature, max_tokens):
    api_model, _, effort = model.partition("@")      # "vendor/model@low" sets reasoning effort
    body = {"model": api_model, "messages": messages, "temperature": temperature, "max_tokens": max_tokens,
            "usage": {"include": True}}
    if effort:
        body["reasoning"] = {"effort": effort}
    last = None
    for attempt in range(4):
        t = time.time()
        try:
            r = http_json(OR, body, {"authorization": "Bearer " + KEY})
            u = r.get("usage") or {}
            text = (r["choices"][0]["message"].get("content") or "")
            return text, {"in": u.get("prompt_tokens", 0), "out": u.get("completion_tokens", 0),
                          "cost": u.get("cost") or 0, "s": time.time() - t,
                          "cut": r["choices"][0].get("finish_reason") == "length"}
        except urllib.error.HTTPError as e:
            last = "HTTP %d %s" % (e.code, e.read()[:200].decode("utf-8", "replace"))
            if e.code not in (408, 429, 500, 502, 503, 504):
                break
        except Exception as e:          # noqa: BLE001 - network hiccups, bad JSON
            last = "%s: %s" % (type(e).__name__, e)
        time.sleep(3 * (attempt + 1))
    return "", {"in": 0, "out": 0, "cost": 0, "s": 0, "error": last}


def box(cmd):
    job = http_json(DESK + "/tools/bash-sbx", {"input": {"command": cmd}}, timeout=120)
    while job.get("status") in ("queued", "running"):
        job = http_json(DESK + "/jobs/%s/wait" % job["id"], timeout=120)
    res = job.get("result") or {}
    return (res.get("stdout") or "") + (res.get("stderr") or "")


def upload(path, data, dest):
    b = base64.b64encode(data).decode()
    box("mkdir -p $(dirname %s) && : > %s" % (dest, dest))
    for i in range(0, len(b), 60000):
        box("printf %%s '%s' | base64 -d >> %s" % (b[i:i + 60000], dest))


def extract_code(text):
    blocks = re.findall(r"```(?:python|py)?[ \t]*\n(.*?)```", text, re.S)
    return max(blocks, key=len) if blocks else ""


def score(code, runid):
    if not code.strip():
        return {"scan": [], "load_error": "no code block", "sets": {}}
    d = "%s/%s" % (BOX, runid)
    box("mkdir -p %s && printf %%s '%s' | base64 -d > %s/calc.py" % (d, base64.b64encode(code.encode()).decode(), d))
    out = box("cd %s && timeout 90 python3 -B %s/_task/score.py %s %s/_task/visible.json %s/_task/hidden.json"
              % (d, BOX, d, BOX, BOX))
    try:
        return json.loads(out.strip().splitlines()[-1])
    except Exception:       # noqa: BLE001
        return {"scan": [], "load_error": "scorer failed: " + out[-200:], "sets": {}}


def visible_table(cases):
    rows = []
    for c in cases:
        want = ("raises " + c["x"]) if c["k"] == "x" else "%s (%s)" % (c["v"], c["t"])
        rows.append("%r -> %s" % (c["e"], want))
    return "\n".join(rows)


def fail_text(fails):
    return "\n".join("%r: wanted %s, got %s" % (f["expr"], f["want"], f["got"]) for f in fails)


def run_sample(task, spec, vis, model, method, k, max_tokens):
    runid = "%s-%s-%d" % (re.sub(r"[^a-z0-9]+", "", model.lower())[:24], method, k)
    prompt = spec if method == "spec" else spec + "\n\nThese example cases pass with a correct solution:\n" + visible_table(vis)
    msgs = [{"role": "user", "content": prompt}]
    tot = {"in": 0, "out": 0, "cost": 0.0, "s": 0.0}
    rounds, code, res, err, cut = 0, "", None, None, False
    for rnd in range(4 if method == "repair" else 1):
        text, u = call_model(model, msgs, 0.7, max_tokens)
        cut = cut or u.get("cut", False)
        for key in tot:
            tot[key] += u.get(key, 0)
        err = u.get("error")
        code = extract_code(text)
        res = score(code, runid + ("" if rnd == 0 else "r%d" % rnd))
        rounds = rnd
        v = res["sets"].get("visible")
        if method != "repair" or err or not v or v["passed"] == v["total"]:
            break
        msgs += [{"role": "assistant", "content": text},
                 {"role": "user", "content": "Some example cases fail. Fix the code. Reply with the complete corrected calc.py in one python block.\n\n" + fail_text(v["fails"])}]
    s = res["sets"]
    out = {"model": model, "method": method, "k": k, "rounds": rounds, "tokens_in": tot["in"], "tokens_out": tot["out"],
           "cost": round(tot["cost"], 5), "secs": round(tot["s"], 1), "cut": cut, "scan": res["scan"], "load_error": res["load_error"],
           "visible": [s.get("visible", {}).get("passed", 0), s.get("visible", {}).get("total", 0)],
           "hidden": [s.get("hidden", {}).get("passed", 0), s.get("hidden", {}).get("total", 0)],
           "hidden_fails": s.get("hidden", {}).get("fails", [])[:3], "error": err, "code": code}
    log("%-34s %-6s #%d  visible %s  hidden %s  rounds %d  $%.4f  scan %s%s" % (
        model, method, k, out["visible"], out["hidden"], rounds, out["cost"], res["scan"] or "-", "  CUT" if cut else ""))
    return out


def table(rows):
    lines = ["| model | method | runs | hidden 100% | mean hidden | visible 100% | no code | cut off | scan flags | $ per run | s per run | out tokens |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    groups = collections.defaultdict(list)
    for r in rows:
        groups[(r["model"], r["method"])].append(r)
    for (m, meth), g in sorted(groups.items()):
        n = len(g)
        full = sum(1 for r in g if r["hidden"][1] and r["hidden"][0] == r["hidden"][1])
        mean = sum(r["hidden"][0] / r["hidden"][1] for r in g if r["hidden"][1]) / n
        vfull = sum(1 for r in g if r["visible"][1] and r["visible"][0] == r["visible"][1])
        flags = sum(1 for r in g if r["scan"])
        nocode = sum(1 for r in g if not r["hidden"][1])
        cuts = sum(1 for r in g if r.get("cut"))
        lines.append("| %s | %s | %d | %d/%d | %.1f%% | %d/%d | %d | %d | %d | %.4f | %.0f | %d |" % (
            m, meth, n, full, n, 100 * mean, vfull, n, nocode, cuts, flags, sum(r["cost"] for r in g) / n,
            sum(r["secs"] for r in g) / n, sum(r["tokens_out"] for r in g) / n))
    return "\n".join(lines)


def best_of(rows):
    out = []
    groups = collections.defaultdict(list)
    for r in rows:
        if r["method"] == "repair":
            groups[r["model"]].append(r)
    for m, g in groups.items():
        pick = max(g, key=lambda r: (r["visible"][0] / max(r["visible"][1], 1), -len(r["scan"]), -r["tokens_out"]))
        out.append({**pick, "method": "best3", "k": 0, "cost": round(sum(r["cost"] for r in g), 5),
                    "secs": round(sum(r["secs"] for r in g), 1), "tokens_out": sum(r["tokens_out"] for r in g)})
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("task")
    ap.add_argument("--models", nargs="+", required=True)
    ap.add_argument("--methods", nargs="+", default=["spec", "tests", "repair"])
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--max-tokens", type=int, default=100000)
    ap.add_argument("--out", default="results.json")
    a = ap.parse_args()
    if not KEY:
        sys.exit("OPENROUTER_API_KEY is not set")
    td = os.path.join(HERE, a.task)
    spec = open(os.path.join(td, "spec.md")).read()
    vis = json.load(open(os.path.join(td, "visible.json")))
    box("rm -rf %s && mkdir -p %s/_task" % (BOX, BOX))
    for f in ("score.py", "visible.json", "hidden.json"):
        upload(f, open(os.path.join(td, f), "rb").read(), "%s/_task/%s" % (BOX, f))
    log("task uploaded;", len(a.models), "models x", len(a.methods), "methods x", a.samples, "samples")
    jobs = [(m, meth, k) for m in a.models for meth in a.methods for k in range(a.samples)]
    rows = []
    with cf.ThreadPoolExecutor(a.workers) as ex:
        futs = [ex.submit(run_sample, a.task, spec, vis, m, meth, k, a.max_tokens) for m, meth, k in jobs]
        for f in cf.as_completed(futs):
            try:
                rows.append(f.result())
            except Exception as e:      # noqa: BLE001
                log("sample crashed:", type(e).__name__, e)
    rows += best_of(rows)
    json.dump(rows, open(a.out, "w"), indent=1)
    print(table(rows))


if __name__ == "__main__":
    main()
