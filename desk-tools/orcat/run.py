#!/usr/bin/env python3
"""orcat: read-only lookups against OpenRouter's public REST API: the model catalog, providers, credit and generation cost.

stdin  {"op": "models",    "query"?, "input_modality"?, "min_context"?, "max_prompt_price"?, "sort"?, "limit"?}
       {"op": "model",     "id": "author/slug"}
       {"op": "endpoints", "id": "author/slug"}       who serves the model: price, context, uptime, quantization
       {"op": "providers"}
       {"op": "credits"}                                total credit bought and used
       {"op": "generation", "id": "gen-..."}            cost, tokens and provider of one finished request
stdout {"op": ..., "count": n, "items": [ {...} ], "truncated": bool}

The base URL and the Authorization header come from keys.json beside this file ($DESKBOX_TOOL_DIR), the "openrouter"
entry, never from the input: a caller that could choose the URL could point the key at a server it controls. Only GETs
to five fixed paths are made. Every id is checked against a strict pattern before it goes into a URL. Nothing here
bills inference.

Stdlib only. Runs on the trusted core as a DeskBox tool with network:true.
"""
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

KEY_NAME = "openrouter"
MAX_ITEMS = 100
DEFAULT_LIMIT = 20
MAX_STR = 300
MAX_OUT = 120_000          # the whole reply; the desk's own cap is far higher
TIMEOUT_S = 25
MODEL_ID = re.compile(r"^[A-Za-z0-9._~-]{1,100}/[A-Za-z0-9._~:-]{1,150}$")
GEN_ID = re.compile(r"^[A-Za-z0-9_-]{4,120}$")
SORTS = ("id", "newest", "context", "price")
MODALITIES = ("text", "image", "audio", "video", "file")


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


def load_entry():
    path = os.environ.get("ORCAT_KEYS") or os.path.join(
        os.environ.get("DESKBOX_TOOL_DIR") or os.path.dirname(os.path.abspath(__file__)), "keys.json")
    try:
        with open(path, encoding="utf-8") as fh:
            keys = json.load(fh)
        entry = keys[KEY_NAME]
        base = entry["base_url"]
        headers = entry.get("headers") or {}
    except (OSError, ValueError, KeyError, TypeError):
        die("orcat: keys.json needs an 'openrouter' entry with base_url and headers; deploy it beside the tool")
    if not isinstance(base, str) or not base.startswith("https://") and not os.environ.get("ORCAT_KEYS"):
        die("orcat: base_url must be https")       # a test may point ORCAT_KEYS at a loopback http server
    if not isinstance(headers, dict):
        die("orcat: headers must be an object")
    return base.rstrip("/"), headers


def get(base, headers, path, query=None):
    """One GET. Returns the decoded JSON, or dies with a short reason that never contains a header."""
    url = base + path + ("?" + urllib.parse.urlencode(query) if query else "")
    h = {"Accept": "application/json", "User-Agent": "enclave-orcat/1"}
    h.update(headers)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h, method="GET"), timeout=TIMEOUT_S) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read(200).decode("utf-8", "replace")
        die(f"orcat: OpenRouter answered HTTP {e.code} for {path}: {detail}"[:400])
    except Exception as e:                      # timeouts, DNS, bad JSON
        die(f"orcat: {e.__class__.__name__} reaching OpenRouter for {path}"[:400])


def clip(v, n=MAX_STR, depth=8):
    """Strings are cut, numbers and bools pass, anything nested is reduced to what it holds, depth-limited."""
    if isinstance(v, str):
        return v if len(v) <= n else v[:n] + "…"
    if isinstance(v, (int, float, bool)) or v is None:
        return v
    if depth <= 0:
        return None
    if isinstance(v, list):
        return [clip(x, n, depth - 1) for x in v[:30]]
    if isinstance(v, dict):
        return {str(k)[:60]: clip(x, n, depth - 1) for k, x in list(v.items())[:30]}
    return str(v)[:n]


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def price_of(m):
    """Dollars per prompt token, or None when unknown. OpenRouter reports -1 for a router whose price depends on the
    model it picks; that is "unknown", not "cheapest"."""
    p = num((m.get("pricing") or {}).get("prompt")) if isinstance(m.get("pricing"), dict) else None
    return p if p is not None and p >= 0 else None


def model_row(m):
    arch = m.get("architecture") if isinstance(m.get("architecture"), dict) else {}
    pricing = m.get("pricing") if isinstance(m.get("pricing"), dict) else {}
    return clip({
        "id": m.get("id"), "name": m.get("name"), "created": m.get("created"),
        "context_length": m.get("context_length"),
        "prompt_per_token": pricing.get("prompt"), "completion_per_token": pricing.get("completion"),
        "input_modalities": arch.get("input_modalities"), "output_modalities": arch.get("output_modalities"),
        "supported_parameters": m.get("supported_parameters"),
    })


def op_models(base, headers, req):
    doc = get(base, headers, "/models")
    rows = [m for m in (doc.get("data") if isinstance(doc, dict) else None) or [] if isinstance(m, dict)]
    q = (req.get("query") or "").lower()
    mod = req.get("input_modality")
    min_ctx = req.get("min_context")
    max_price = req.get("max_prompt_price")
    out = []
    for m in rows:
        if q and q not in (str(m.get("id", "")) + " " + str(m.get("name", ""))).lower():
            continue
        arch = m.get("architecture") if isinstance(m.get("architecture"), dict) else {}
        if mod and mod not in (arch.get("input_modalities") or []):
            continue
        if min_ctx is not None and not (num(m.get("context_length")) or 0) >= min_ctx:
            continue
        price = price_of(m)
        if max_price is not None and (price is None or price > max_price):
            continue
        out.append((m, price))
    sort = req.get("sort", "id")
    if sort == "newest":
        out.sort(key=lambda t: -(num(t[0].get("created")) or 0))
    elif sort == "context":
        out.sort(key=lambda t: -(num(t[0].get("context_length")) or 0))
    elif sort == "price":
        out.sort(key=lambda t: (t[1] is None, t[1] or 0))
    else:
        out.sort(key=lambda t: str(t[0].get("id", "")))
    limit = req.get("limit", DEFAULT_LIMIT)
    return [model_row(m) for m, _ in out[:limit]], len(out) > limit


def op_model(base, headers, req):
    doc = get(base, headers, "/models")
    for m in (doc.get("data") if isinstance(doc, dict) else None) or []:
        if isinstance(m, dict) and m.get("id") == req["id"]:
            row = model_row(m)
            row["description"] = clip(m.get("description") or "", 2000)
            row["top_provider"] = clip(m.get("top_provider"))
            row["default_parameters"] = clip(m.get("default_parameters"))
            return [row], False
    die(f"orcat: no model {req['id']!r} in the catalog (try op models with a query)")


def op_endpoints(base, headers, req):
    author, slug = req["id"].split("/", 1)
    doc = get(base, headers, "/models/%s/%s/endpoints" % (urllib.parse.quote(author, safe=""), urllib.parse.quote(slug, safe="")))
    data = doc.get("data") if isinstance(doc, dict) else None
    eps = (data.get("endpoints") if isinstance(data, dict) else None) or []
    keep = ("provider_name", "name", "tag", "quantization", "context_length", "max_completion_tokens", "max_prompt_tokens",
            "pricing", "uptime_last_30m", "supported_parameters", "status")
    rows = [e for e in eps if isinstance(e, dict)]
    return [clip({k: e.get(k) for k in keep if k in e}) for e in rows[:MAX_ITEMS]], len(rows) > MAX_ITEMS


def op_providers(base, headers, req):
    doc = get(base, headers, "/providers")
    rows = [p for p in (doc.get("data") if isinstance(doc, dict) else None) or [] if isinstance(p, dict)]
    return [clip({k: p.get(k) for k in ("name", "slug", "privacy_policy_url", "terms_of_service_url", "status_page_url") if k in p})
            for p in rows][:MAX_ITEMS], len(rows) > MAX_ITEMS


def op_credits(base, headers, req):
    doc = get(base, headers, "/credits")
    d = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(d, dict):
        die("orcat: unexpected /credits reply")
    total, used = num(d.get("total_credits")), num(d.get("total_usage"))
    row = {"total_credits": total, "total_usage": used}
    if total is not None and used is not None:
        row["remaining"] = round(total - used, 6)
    return [row], False


def op_generation(base, headers, req):
    doc = get(base, headers, "/generation", {"id": req["id"]})
    d = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(d, dict):
        die("orcat: unexpected /generation reply")
    keep = ("id", "model", "provider_name", "total_cost", "usage", "cache_discount", "tokens_prompt", "tokens_completion",
            "native_tokens_prompt", "native_tokens_completion", "native_tokens_reasoning", "latency", "generation_time",
            "finish_reason", "created_at", "streamed", "cancelled")
    return [clip({k: d.get(k) for k in keep if k in d})], False


OPS = {"models": op_models, "model": op_model, "endpoints": op_endpoints, "providers": op_providers,
       "credits": op_credits, "generation": op_generation}


def check(req):
    """Refuse a malformed request before any network call. The desk validates tcs.yaml too; this is the second lock."""
    if not isinstance(req, dict):
        die("orcat: input must be an object")
    op = req.get("op")
    if op not in OPS:
        die("orcat: op must be one of " + ", ".join(OPS))
    if op in ("model", "endpoints") and not (isinstance(req.get("id"), str) and MODEL_ID.fullmatch(req["id"])
                                             and not {".", ".."} & set(req["id"].split("/"))):
        die("orcat: id must look like author/slug")      # "." and ".." are dot segments: ../credits would walk out of /models
    if op == "generation" and not (isinstance(req.get("id"), str) and GEN_ID.fullmatch(req["id"])):
        die("orcat: id is not a generation id")
    if op == "models":
        if "limit" in req and not (isinstance(req["limit"], int) and not isinstance(req["limit"], bool)
                                   and 1 <= req["limit"] <= MAX_ITEMS):
            die(f"orcat: limit must be 1..{MAX_ITEMS}")
        if req.get("sort", "id") not in SORTS:
            die("orcat: sort must be one of " + ", ".join(SORTS))
        if "input_modality" in req and req["input_modality"] not in MODALITIES:
            die("orcat: input_modality must be one of " + ", ".join(MODALITIES))
        for k in ("min_context", "max_prompt_price"):
            if k in req and (isinstance(req[k], bool) or not isinstance(req[k], (int, float)) or req[k] < 0 or req[k] != req[k]):
                die(f"orcat: {k} must be a non-negative number")
        if "query" in req and not (isinstance(req["query"], str) and len(req["query"]) <= 100):
            die("orcat: query must be a string up to 100 characters")
    return op


def main():
    try:
        req = json.load(sys.stdin)
    except (ValueError, RecursionError):
        die("orcat: input is not JSON")
    op = check(req)
    base, headers = load_entry()
    items, truncated = OPS[op](base, headers, req)
    doc = {"op": op, "count": len(items), "items": items, "truncated": bool(truncated)}
    while len(json.dumps(doc)) > MAX_OUT and doc["items"]:
        doc["items"] = doc["items"][: max(1, len(doc["items"]) // 2)] if len(doc["items"]) > 1 else []
        doc["count"], doc["truncated"] = len(doc["items"]), True
    json.dump(doc, sys.stdout)


if __name__ == "__main__":
    main()
