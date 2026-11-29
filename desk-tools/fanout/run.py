#!/usr/bin/env python3
"""fanout: ask N models the same question, then have one model synthesize them and add its own take.

stdin  {"prompt": "...", "system"?, "thinking"?: bool, "stubs"?: [{"name", "model", "key"?}], "synthesizer"?: {"backend"?, "model"?, "key"?},
        "max_tokens"?, "temperature"?, "timeout_s"?}
stdout {"synthesizer": {...}, "answers": [every model's full reply], "ok_count": n}

Every stub gets a byte-for-byte identical request body except for `model`. What differs per provider is the
base URL and the headers, and both come from keys.json beside this file ($DESKBOX_TOOL_DIR), never from the
input: a caller that could choose the URL could point a key at a server it controls.

keys.json (written at deploy time, never committed, 0600):
  {"openrouter": {"base_url": "https://openrouter.ai/api/v1", "headers": {"Authorization": "Bearer sk-or-..."}}}
A stub's `key` names an entry (default "openrouter"). An OpenAI-compatible /chat/completions endpoint is assumed;
a provider with a different body needs its own entry behind a compatible endpoint (Anthropic offers one).

Stdlib only. Runs on the trusted core as a DeskBox tool with network:true.
"""
import json
import math
import os
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# The default spread: the eight OpenRouter models Ryan picked on 2026-11-21.
DEFAULT_STUBS = [
    {"name": "gemini-3.8-flash", "model": "google/gemini-3.8-flash"},
    {"name": "muse-ember", "model": "meta/muse-ember"},
    {"name": "inkling-2-small", "model": "thinkingmachines/inkling-2-small"},
    {"name": "schematron-v2-turbo", "model": "inference-net/schematron-v2-turbo"},
    {"name": "deepseek-v4.1-flash", "model": "deepseek/deepseek-v4.1-flash-1017"},
    {"name": "midm-k-3.0-pro", "model": "kt/midm-k-3.0-pro"},
    {"name": "glm-flash-latest", "model": "~z-ai/glm-flash-latest"},
    {"name": "hy4-flash", "model": "tencent/hy4-flash"},
]
DEFAULT_SYNTH_MODEL = "anthropic/claude-fable-5.2"   # OpenRouter slug, for backend "api"
DEFAULT_CLI_MODEL = "claude-fable-5-2"               # Anthropic model id, for backend "cli"
DEFAULT_KEY = "openrouter"
REASONING_OFF = {"enabled": False}
REASONING_FLOOR = {"effort": "minimal"}   # for models that refuse REASONING_OFF
MAX_STUBS = 16
MAX_NOTE_CHARS = 4000
MAX_ANSWER_CHARS = 16000     # an answer longer than this is cut; the models are told (see cap_note)
DEFAULT_TIMEOUT_S = 90

SYNTH_SYSTEM = (
    "You are the synthesizer. You are shown one question and the full answers of several named models. Do not rank or "
    "grade them. Reply with one JSON object and nothing else: "
    '{"synthesis": "<one final answer that takes the strongest parts of all of them and resolves conflicts by reasoning, '
    'not a summary of who said what>", '
    '"agreement": "<what most of the models agree on>", '
    '"differences": "<where they differ or contradict, naming the models, and which side you think is right and why>", '
    '"two_cents": "<your own view: what all of them missed or got wrong, and what you would add>"}'
)


def cap_note():
    return (f"Length limit: your reply is cut off after {MAX_ANSWER_CHARS} characters (about {MAX_ANSWER_CHARS // 4} tokens), "
            "and a cut-off answer is treated as incomplete. Put the most important content first, be complete but concise, "
            "and finish within the limit.")


def die(msg, code=1):
    print(msg, file=sys.stderr)
    sys.exit(code)


def load_keys():
    base = os.environ.get("FANOUT_KEYS") or os.path.join(
        os.environ.get("DESKBOX_TOOL_DIR") or os.path.dirname(os.path.abspath(__file__)), "keys.json")
    try:
        with open(base, encoding="utf-8") as fh:
            keys = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        die(f"fanout: cannot read keys.json ({e.__class__.__name__}); deploy it beside the tool")
    if not isinstance(keys, dict):
        die("fanout: keys.json must be an object of {name: {base_url, headers}}")
    return keys


def chat(entry, model, messages, params, timeout):
    """One /chat/completions call. Returns (text, error); never raises, never echoes headers."""
    body = {"model": model, "messages": messages}
    body.update(params)
    headers = {"Content-Type": "application/json", "User-Agent": "enclave-fanout/1"}
    headers.update(entry.get("headers") or {})
    req = urllib.request.Request(entry["base_url"].rstrip("/") + "/chat/completions",
                                 data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            doc = json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read(300).decode("utf-8", "replace")
        return None, f"HTTP {e.code}: {detail}"[:300]
    except Exception as e:  # timeouts, DNS, bad JSON
        return None, f"{e.__class__.__name__}: {e}"[:300]
    try:
        content = doc["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        err = doc.get("error") if isinstance(doc, dict) else None
        return None, ("provider error: " + json.dumps(err))[:300] if err else "no choices in response"
    if isinstance(content, list):  # content parts; a part with no text (an image, a null) contributes nothing
        content = "".join(p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str))
    content = content.strip() if isinstance(content, str) else ""
    if content:
        return content, None
    # Reasoning models can spend the whole token budget thinking and never write an answer.
    first = doc["choices"][0]
    if isinstance(first, dict) and first.get("finish_reason") == "length":
        return None, "no answer: hit max_tokens before finishing (a reasoning model? raise max_tokens)"
    return None, "empty answer"


def cli_chat(keys, model, system, user, timeout):
    """The synthesizer through Claude Code's headless mode, so it bills to the Claude Code subscription, not an API key.
    keys.json carries {"claude_cli": {"env": {"CLAUDE_CODE_OAUTH_TOKEN": "<from `claude setup-token`>"}}}, and optionally
    "path" if the binary is not /usr/bin/claude. A token, not a login, because the job's filesystem is read-only apart
    from a tmpfs /tmp: nothing about the login has to persist or be refreshed on disk. Returns (text, error); never raises."""
    conf = keys.get("claude_cli") or {}
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp"),
           "DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    env.update(conf.get("env") or {})
    cmd = [conf.get("path") or "claude", "-p", "--model", model, "--system-prompt", system, "--tools", "",
           "--no-session-persistence", "--disable-slash-commands", "--setting-sources", "",
           "--strict-mcp-config", "--output-format", "text"]
    try:
        r = subprocess.run(cmd, input=user, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout, env=env)
    except FileNotFoundError:
        return None, "claude CLI not found; install it on the core or set claude_cli.path in keys.json"
    except subprocess.TimeoutExpired:
        return None, f"claude CLI timed out after {timeout}s"
    if r.returncode != 0:
        return None, ("claude CLI exit %d: %s" % (r.returncode, (r.stderr or r.stdout).strip()))[:300]
    text = r.stdout.strip()
    return (text, None) if text else (None, "empty answer")


def ask_stub(stub, keys, messages, params, timeout):
    """One model's answer. Never raises: a surprise from one provider is that model's error, not everyone's."""
    t0 = time.time()
    try:
        return _ask_stub(stub, keys, messages, params, timeout, t0)
    except Exception as e:
        return {"name": stub["name"], "model": stub["model"], "ok": False, "text": "",
                "error": f"{e.__class__.__name__}: {e}"[:300], "ms": int((time.time() - t0) * 1000)}


def _ask_stub(stub, keys, messages, params, timeout, t0):
    entry = keys.get(stub.get("key") or DEFAULT_KEY)
    if not entry:
        text, err = None, f"no keys.json entry named {stub.get('key') or DEFAULT_KEY!r}"
    else:
        text, err = chat(entry, stub["model"], messages, params, timeout)
        if err and "Reasoning is mandatory" in err and params.get("reasoning") == REASONING_OFF:
            text, err = chat(entry, stub["model"], messages, dict(params, reasoning=REASONING_FLOOR), timeout)
    return {"name": stub["name"], "model": stub["model"], "ok": text is not None,
            "text": (text or "")[:MAX_ANSWER_CHARS], "error": err or "", "ms": int((time.time() - t0) * 1000)}


def parse_json(text):
    """The first JSON object in the text. Prose around it, even prose with braces, does not stop it being found."""
    dec = json.JSONDecoder()
    i = text.find("{")
    while i >= 0:
        try:
            doc, _ = dec.raw_decode(text, i)
        except (ValueError, RecursionError):
            doc = None
        if isinstance(doc, dict):
            return doc
        i = text.find("{", i + 1)
    return None


def empty_synth(model, error=""):
    return {"model": model, "synthesis": "", "agreement": "", "differences": "", "two_cents": "", "error": error}


def synthesize(question, good, keys, spec, params, timeout):
    """good: the ok answers. The synthesizer sees the model names so it can compare and contrast them."""
    listing = "\n\n".join(f"--- {a['name']} ({a['model']}) ---\n{a['text']}" for a in good)
    user = f"Question:\n{question}\n\n{listing}"
    cli = spec.get("backend") == "cli"
    model = spec.get("model") or (DEFAULT_CLI_MODEL if cli else DEFAULT_SYNTH_MODEL)
    out = empty_synth(model)
    if cli:
        text, err = cli_chat(keys, model, SYNTH_SYSTEM, user, timeout)
    else:
        entry = keys.get(spec.get("key") or DEFAULT_KEY)
        if not entry:
            out["error"] = f"no keys.json entry named {spec.get('key') or DEFAULT_KEY!r}"
            return out
        messages = [{"role": "system", "content": SYNTH_SYSTEM}, {"role": "user", "content": user}]
        text, err = chat(entry, model, messages, params, timeout)
    if err:
        out["error"] = err
        return out
    doc = parse_json(text)
    if doc is None:       # keep what it said rather than lose it
        out["error"] = "synthesizer did not return JSON; its raw text is in synthesis"
        out["synthesis"] = text[:MAX_ANSWER_CHARS]
        return out
    out["synthesis"] = str(doc.get("synthesis", ""))[:MAX_ANSWER_CHARS]
    for k in ("agreement", "differences", "two_cents"):
        out[k] = str(doc.get(k, ""))[:MAX_NOTE_CHARS]
    return out


def main():
    try:
        req = json.load(sys.stdin)
    except json.JSONDecodeError as e:
        die(f"bad input JSON: {e}")
    except RecursionError:
        die("bad input JSON: nested too deep")
    # Everything is checked before any model is called: a bad request must not spend money first.
    if not isinstance(req, dict):
        die("input must be an object")
    prompt = req.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        die("prompt is required")
    stubs = DEFAULT_STUBS if req.get("stubs") is None else req["stubs"]      # [] is a request for nothing, not for the defaults
    if not isinstance(stubs, list) or not stubs or not all(
            isinstance(s, dict) and isinstance(s.get("name"), str) and isinstance(s.get("model"), str)
            and isinstance(s.get("key", DEFAULT_KEY), str) for s in stubs):
        die("stubs must be a list of {name, model, key?} with string values")
    if len(stubs) > MAX_STUBS:
        die(f"at most {MAX_STUBS} stubs")
    names = [s["name"] for s in stubs]
    if len(set(names)) != len(names):
        die("stub names must be unique")
    spec = req.get("synthesizer") or {}
    if not isinstance(spec, dict):
        die("synthesizer must be an object")
    if spec.get("backend", "api") not in ("api", "cli", "none"):
        die("synthesizer.backend must be api, cli or none")
    for k in ("model", "key"):
        if k in spec and not isinstance(spec[k], str):
            die(f"synthesizer.{k} must be a string")
    if req.get("system") is not None and not isinstance(req["system"], str):
        die("system must be a string")
    if any(isinstance(req.get(k), bool) for k in ("timeout_s", "max_tokens", "temperature")):
        die("timeout_s, max_tokens and temperature must be numbers, not true or false")
    try:
        timeout = DEFAULT_TIMEOUT_S if req.get("timeout_s") is None else int(req["timeout_s"])
        max_tokens = None if req.get("max_tokens") is None else int(req["max_tokens"])
        temperature = float(req["temperature"]) if req.get("temperature") is not None else None
    except (TypeError, ValueError, OverflowError):
        die("timeout_s, max_tokens and temperature must be numbers")
    if timeout < 1 or (max_tokens is not None and max_tokens < 1) or (temperature is not None and not math.isfinite(temperature)):
        die("timeout_s and max_tokens must be positive; temperature a number")

    params = {}
    if not req.get("thinking"):
        # OpenRouter's unified switch. Reasoning models otherwise spend the token budget thinking and can return nothing.
        # Models without reasoning ignore it. A model whose reasoning is mandatory answers HTTP 400; ask_stub retries that
        # one model with the lowest effort it accepts (see REASONING_FLOOR).
        params["reasoning"] = REASONING_OFF
    if max_tokens is not None:
        params["max_tokens"] = max_tokens
    if temperature is not None:
        params["temperature"] = temperature

    system = (req["system"].rstrip() + "\n\n" if req.get("system") else "") + cap_note()
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]

    keys = load_keys()
    with ThreadPoolExecutor(max_workers=len(stubs)) as pool:
        answers = list(pool.map(lambda s: ask_stub(s, keys, messages, params, timeout), stubs))
    good = [a for a in answers if a["ok"]]

    if spec.get("backend") == "none":     # answers only: the caller reads and combines them itself
        synth = empty_synth("")
    elif good:
        synth = synthesize(prompt, good, keys, spec, {"max_tokens": 8000}, timeout)
    else:
        synth = empty_synth(spec.get("model") or DEFAULT_SYNTH_MODEL, "no model returned an answer")
    # `answers` is always every model's full reply, in the order asked, so they can be compared directly.
    json.dump({"synthesizer": synth, "answers": answers, "ok_count": len(good)}, sys.stdout)


if __name__ == "__main__":
    main()
