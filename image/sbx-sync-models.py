#!/usr/bin/env python3
"""sbx-sync-models: add the OpenRouter models Pi does not know yet to Pi's models.json, from OpenRouter's live catalog.

Installed as /usr/local/sbin/sbx-sync-models and run daily by sbx-sync-models.timer (and by hand). Pi's own OpenRouter list is
fixed when Pi is built, so a model released since then is missing from the web UI's picker even though OpenRouter serves it.
Pi reads <agent-dir>/models.json when a session starts, and "a models entry adds a model on that provider", so this writes
entries for the models Pi lacks and nothing else.

What it does, in order:
  1. GET the public catalog (https://openrouter.ai/api/v1/models, no key). Size-capped, every field checked.
  2. Ask the bridge (loopback) what Pi lists now: a throwaway session, get_available_models, deleted again. The models Pi has
     built in are what it lists minus the ids this script added last time (kept in models.sync.json beside models.json).
  3. For each catalog model that is not built in, has a text output and a real price, write one entry: name, reasoning,
     input kinds, price per million tokens, context window, max output, and the `compat` block most of Pi's own OpenRouter
     entries share (the API's quirks, such as no developer role).
  4. Write models.json (pibridge, 0600) and the sidecar, only when something changed. Other providers and other keys in
     models.json are left alone. A model OpenRouter dropped is removed; a hand-written entry is never touched.

A session already running keeps the list it started with; a new session sees the change. Nothing here sends a prompt or
spends credit. Catalog or bridge unreachable: nothing is changed and the exit status is 1.

Environment (for tests): SBX_MODELS_URL, SBX_BRIDGE_URL, SBX_AGENT_DIR, SBX_CWD, SBX_OWNER ("" skips chown).
"""
import collections
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request

CATALOG_URL = os.environ.get("SBX_MODELS_URL", "https://openrouter.ai/api/v1/models")
BRIDGE = os.environ.get("SBX_BRIDGE_URL", "http://127.0.0.1:9760").rstrip("/")
AGENT_DIR = os.environ.get("SBX_AGENT_DIR", "/var/lib/pi-bridge/.pi/agent")
CWD = os.environ.get("SBX_CWD", "/var/lib/pi-bridge-work")
OWNER = os.environ.get("SBX_OWNER", "pibridge:pibridge")
PROVIDER = "openrouter"
POLICY = os.environ.get("SBX_FW_POLICY", "/etc/sbxfw/policy.json")
MAX_CATALOG = 8 * 1024 * 1024
MAX_MODELS = 800
ID_RE = re.compile(r"^[A-Za-z0-9._~:/@+-]{1,200}$")


def die(msg, code=1):
    print("sbx-sync-models: " + msg, file=sys.stderr)
    sys.exit(code)


def http_json(url, method="GET", body=None, timeout=30, cap=MAX_CATALOG):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "User-Agent": "enclave-sync-models/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(cap + 1)
    except (OSError, urllib.error.URLError) as e:
        die("%s %s: %s" % (method, url, e.__class__.__name__))
    if len(raw) > cap:
        die("%s answered with more than %d bytes" % (url, cap))
    try:
        return json.loads(raw or b"null")
    except ValueError:
        die("%s did not answer with JSON" % url)


def build_window_open(now=None):
    """True while the operator has the build firewall profile active. Listing Pi's models opens a bridge session, and
    every new session locks the firewall down to the session profile, which would close that window behind their back.
    An unreadable or odd policy file counts as no window: the sync then runs, as it always did."""
    try:
        with open(POLICY, encoding="utf-8") as f:
            p = json.load(f)
    except (OSError, ValueError, RecursionError):
        return False
    if not isinstance(p, dict) or p.get("active") != "build":
        return False
    until = p.get("active_until", 0)
    if not isinstance(until, int) or isinstance(until, bool) or until < 0:
        return False
    return until == 0 or until > (time.time() if now is None else now)


def pi_openrouter_models():
    """What Pi lists for the openrouter provider right now, via a throwaway bridge session."""
    s = http_json(BRIDGE + "/sessions", "POST", {"cwd": CWD}, timeout=30)
    sid = s.get("id") if isinstance(s, dict) else None
    if not isinstance(sid, str) or not re.fullmatch(r"[0-9a-f]{12}", sid):
        die("the bridge did not create a session")
    try:
        r = http_json("%s/sessions/%s/command?timeout=60" % (BRIDGE, sid), "POST", {"type": "get_available_models"}, timeout=70)
    finally:
        try:
            urllib.request.urlopen(urllib.request.Request("%s/sessions/%s" % (BRIDGE, sid), method="DELETE"), timeout=20).read()
        except (OSError, urllib.error.URLError):
            pass
    models = r.get("data", {}).get("models") if isinstance(r, dict) and r.get("success") else None
    if not isinstance(models, list):
        die("the bridge did not return Pi's model list")
    return [m for m in models if isinstance(m, dict) and m.get("provider") == PROVIDER and isinstance(m.get("id"), str)]


def per_million(v):
    try:
        x = float(v) * 1e6
    except (TypeError, ValueError):
        return None
    return None if x < 0 or x != x or x == float("inf") else round(x, 6)


def entry_for(m, compat):
    """One models.json entry from a catalog model, or None if it is not something Pi can chat with."""
    if not isinstance(m, dict):
        return None
    mid = m.get("id")
    if not isinstance(mid, str) or not ID_RE.fullmatch(mid) or mid.endswith(":batch"):   # batch-API variants are not for chat
        return None
    arch = m.get("architecture") if isinstance(m.get("architecture"), dict) else {}
    if "text" not in (arch.get("output_modalities") or []):
        return None
    pricing = m.get("pricing") if isinstance(m.get("pricing"), dict) else {}
    pin, pout = per_million(pricing.get("prompt")), per_million(pricing.get("completion"))
    if pin is None or pout is None:            # a router's -1 and a missing price are not prices
        return None
    ctx = m.get("context_length")
    if not isinstance(ctx, (int, float)) or isinstance(ctx, bool) or ctx < 1024:
        return None
    ctx = int(ctx)
    top = m.get("top_provider") if isinstance(m.get("top_provider"), dict) else {}
    mx = top.get("max_completion_tokens")
    mx = int(mx) if isinstance(mx, (int, float)) and not isinstance(mx, bool) and mx > 0 else min(ctx, 32768)
    params = m.get("supported_parameters") if isinstance(m.get("supported_parameters"), list) else []
    ins = ["text"] + (["image"] if "image" in (arch.get("input_modalities") or []) else [])
    e = {"id": mid, "name": str(m.get("name") or mid)[:120],
         "reasoning": "reasoning" in params or "include_reasoning" in params,
         "input": ins,
         "cost": {"input": pin, "output": pout, "cacheRead": per_million(pricing.get("input_cache_read")) or 0,
                  "cacheWrite": per_million(pricing.get("input_cache_write")) or 0},
         "contextWindow": ctx, "maxTokens": min(mx, ctx)}
    if compat:
        e["compat"] = compat
    return e


def common_compat(builtin):
    """The compat block most of Pi's own OpenRouter entries share, or None."""
    c = collections.Counter(json.dumps(m["compat"], sort_keys=True) for m in builtin if isinstance(m.get("compat"), dict))
    return json.loads(c.most_common(1)[0][0]) if c else None


def plan(catalog, pi_models, ours_before):
    """(entries to write, builtin ids). Pure: no files, no network."""
    pi_ids = {m["id"] for m in pi_models}
    builtin_ids = pi_ids - set(ours_before)
    compat = common_compat([m for m in pi_models if m["id"] in builtin_ids])
    entries = []
    for m in catalog:
        if isinstance(m, dict) and m.get("id") in builtin_ids:
            continue
        e = entry_for(m, compat)
        if e:
            entries.append(e)
        if len(entries) >= MAX_MODELS:
            break
    entries.sort(key=lambda e: e["id"])
    return entries, builtin_ids


def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, type(default)) else default
    except (OSError, ValueError):
        return default


def write_atomic(path, text):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(prefix=".sync-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if OWNER:
            shutil.chown(tmp, *OWNER.split(":"))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main():
    if OWNER and os.geteuid() != 0:
        die("run as root")
    if build_window_open():
        print("sbx-sync-models: the build firewall window is open; skipped so it stays open (next run tries again)")
        return
    doc = http_json(CATALOG_URL)
    catalog = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(catalog, list) or not catalog:
        die("the catalog has no models; nothing changed")
    mpath = os.path.join(AGENT_DIR, "models.json")
    spath = os.path.join(AGENT_DIR, "models.sync.json")
    ours_before = [i for i in read_json(spath, {}).get("ids", []) if isinstance(i, str)]
    pi_models = pi_openrouter_models()
    entries, builtin_ids = plan(catalog, pi_models, ours_before)

    cfg = read_json(mpath, {})
    prov = cfg.setdefault("providers", {}).setdefault(PROVIDER, {})
    mine = {e["id"] for e in entries}
    kept = [m for m in prov.get("models", []) if isinstance(m, dict) and m.get("id") not in set(ours_before) | mine]
    new_models = kept + entries                 # a hand-written entry stays; ours are replaced wholesale
    if new_models:
        prov["models"] = new_models
    else:
        prov.pop("models", None)
        if not prov:
            cfg["providers"].pop(PROVIDER, None)
    text = json.dumps(cfg, indent=2) + "\n"
    stext = json.dumps({"ids": sorted(mine)}, indent=2) + "\n"
    changed = False
    for path, body in ((mpath, text), (spath, stext)):
        try:
            with open(path, encoding="utf-8") as f:
                if f.read() == body:
                    continue
        except OSError:
            pass
        write_atomic(path, body)
        changed = True
    added = sorted(mine - set(ours_before))
    removed = sorted(set(ours_before) - mine)
    print("sbx-sync-models: %d built in, %d added by this script (+%d, -%d)%s" % (
        len(builtin_ids), len(mine), len(added), len(removed), "" if changed else "; nothing to change"))
    for i in added[:15]:
        print("  + " + i)
    for i in removed[:15]:
        print("  - " + i)


if __name__ == "__main__":
    main()
