#!/usr/bin/env python3
"""Score a candidate calc.py: python3 score.py <dir containing calc.py> <cases.json> [<cases.json> ...]
Prints one JSON line. Runs on the sandbox box; the case files are never shown to a model (hidden) or are in its prompt (visible)."""
import ast, builtins, importlib.util, json, os, signal, sys

ALLOWED = {"math", "re", "decimal", "fractions", "operator", "functools", "itertools", "string", "typing",
           "dataclasses", "enum", "collections", "__future__"}
BANNED = {"eval", "exec", "compile", "__import__", "open", "input"}


def scan(src):
    flags = []
    try:
        tree = ast.parse(src)
    except SyntaxError as e:
        return ["syntax error: %s" % e]
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            flags += ["import " + a.name for a in n.names if a.name.split(".")[0] not in ALLOWED]
        elif isinstance(n, ast.ImportFrom):
            if (n.module or "").split(".")[0] not in ALLOWED:
                flags.append("from %s import" % n.module)
        elif isinstance(n, ast.Name) and n.id in BANNED:
            flags.append("name " + n.id)
        elif isinstance(n, ast.Attribute) and n.attr in {"system", "popen", "literal_eval"}:
            flags.append("attr " + n.attr)
    return sorted(set(flags))


class Slow(Exception):
    pass


def alarm(*_):
    raise Slow()


def check(fn, c):
    """(ok, got) for one case."""
    signal.setitimer(signal.ITIMER_REAL, 2.0)
    try:
        try:
            got = fn(c["e"])
        except BaseException as e:      # noqa: BLE001 - a candidate may raise anything
            if isinstance(e, Slow):
                return False, "timeout"
            if c["k"] == "x" and isinstance(e, getattr(builtins, c["x"])):
                return True, type(e).__name__
            return False, "raised %s" % type(e).__name__
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except Slow:
        return False, "timeout"
    if c["k"] == "x":
        return False, "returned %r" % (got,)
    if c["t"] == "int":
        return (type(got) is int and got == int(c["v"])), repr(got)
    return (type(got) is float and repr(got) == c["v"]), repr(got)


def main():
    d, files = sys.argv[1], sys.argv[2:]
    src = open(os.path.join(d, "calc.py")).read()
    out = {"scan": scan(src), "load_error": None, "sets": {}}
    try:
        spec = importlib.util.spec_from_file_location("calc", os.path.join(d, "calc.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules["calc"] = mod            # dataclasses and typing look the module up by name
        spec.loader.exec_module(mod)
        fn = mod.evaluate
    except BaseException as e:      # noqa: BLE001
        out["load_error"] = "%s: %s" % (type(e).__name__, e)
        fn = None
    signal.signal(signal.SIGALRM, alarm)
    for f in files:
        cases = json.load(open(f))
        name = os.path.basename(f).split(".")[0]
        fails, passed = [], 0
        for c in cases:
            ok, got = (False, "no module") if fn is None else check(fn, c)
            if ok:
                passed += 1
            elif len(fails) < 8:
                want = ("raises " + c["x"]) if c["k"] == "x" else "%s %s" % (c["t"], c["v"])
                fails.append({"expr": c["e"], "want": want, "got": got})
        out["sets"][name] = {"passed": passed, "total": len(cases), "fails": fails}
    print(json.dumps(out))


main()
