#!/usr/bin/env python3
"""Writes visible.json and hidden.json. The expected values come from Python's own eval, so Python is the oracle.
The hidden set is the visible-style edge cases plus a seeded random fuzz; it is never put in a prompt."""
import json, math, random, sys

VISIBLE_VALUES = ["1+2", "2*3+4", "2+3*4", "(2+3)*4", "7/2", "4/2", "7//2", "-7//2", "7%3", "-7%3", "2**10", "2**3**2",
                  "-2**2", "2**-1", "--3", "+-+3", "1.5+2", ".5*4", "5.*2", "1e3", "2e-2*5", "  3 +  4  ", "10/4*2",
                  "100-10-5", "2**0.5", "2*(3+4)*5", "-(2+3)", "9%4*3", "1-2-3-4", "((((8))))"]
VISIBLE_ERRORS = [("", "ValueError"), ("   ", "ValueError"), ("1+", "ValueError"), ("(1", "ValueError"),
                  ("1)", "ValueError"), ("1 2", "ValueError"), ("*3", "ValueError"), ("1+*2", "ValueError"),
                  ("abc", "ValueError"), ("1/0", "ZeroDivisionError"), ("1//0", "ZeroDivisionError"),
                  ("5%0", "ZeroDivisionError")]

HIDDEN_VALUES = ["2**-2**2", "-(-3)", "(((7)))", "1-(-1)", "-(2+3)*2", "2*(3+4)**2", "1e308*10", "-1e308*10", "0.1+0.2",
                 "3.0//2", "-3.5%2", "7%-3", "-7%-3", "2**100", "10**20//3", "1e2**2", "5-+3", "5- -3", "5--3", "5---3",
                 "1+2+3+4+5+6+7+8+9+10", "2**3*2", "2*3**2", "-3**2", "(-3)**2", "-3**-2", "2**-3**2", "0**0", "0.0**0",
                 "0*-1.0", "-0.0", "-0.0+0.0", "1e400", "-1e400", "1e-400", "10%3.5", "-10%3.5", "10//-3", "10.5//3",
                 "-10.5//3", "7/-2", "1/3", "2/3*3", "0.5**2", "4**0.5", "4**-0.5", "(2)**(3)", "(-2)**3", "(-2)**-3",
                 "((1+2)*(3+4))/7", "1.5e3+2.5E-1", "5.e1", ".5e1", "00.5", "100000000000*100000000000", "7//2*2+7%2",
                 "8/4/2", "8/(4/2)", "2**2**2**2", "-(-(-(1)))", "(1+2)*3-4/2", "3 \t+\t4", "\t7 // 2\t", "2 ** 3", "1e0",
                 "9007199254740993+0.0", "9007199254740993*1.0", "0.1*3", "1e16+1", "123456789*987654321"]
HIDDEN_ERRORS = [("1_000", "ValueError"), ("0x10", "ValueError"), ("0b1", "ValueError"), ("1j", "ValueError"),
                 ("1..2", "ValueError"), ("1.2.3", "ValueError"), ("1e", "ValueError"), ("1e+", "ValueError"),
                 ("()", "ValueError"), ("(+)", "ValueError"), ("2 3", "ValueError"), ("2(3)", "ValueError"),
                 ("(2)(3)", "ValueError"), ("(2)3", "ValueError"), ("2**", "ValueError"), ("**2", "ValueError"),
                 ("//2", "ValueError"), ("1+2)", "ValueError"), ("1 +", "ValueError"), ("+", "ValueError"),
                 ("-", "ValueError"), ("1 2 3", "ValueError"), ("True", "ValueError"), ("1if 2else 3", "ValueError"),
                 ("1;2", "ValueError"), ("1,2", "ValueError"), ("١٢", "ValueError"), ("1 +\n2", "ValueError"),
                 ("2^3", "ValueError"), ("2x", "ValueError"), ("x2", "ValueError"), ("1e5.5", "ValueError"), (".", "ValueError"),
                 ("1/0.0", "ZeroDivisionError"), ("0**-1", "ZeroDivisionError"), ("1%0.0", "ZeroDivisionError"),
                 ("5//0.0", "ZeroDivisionError"), ("0.0**-1", "ZeroDivisionError"), ("1/(2-2)", "ZeroDivisionError"),
                 ("3%(1-1)", "ZeroDivisionError"), ("1+(2/0)", "ZeroDivisionError"), ("0**-0.5", "ZeroDivisionError")]


def oracle(expr):
    try:
        v = eval(expr, {"__builtins__": {}}, {})
    except ZeroDivisionError:
        return {"e": expr, "k": "x", "x": "ZeroDivisionError"}
    except (OverflowError, SyntaxError, ValueError, TypeError):
        return None
    if type(v) not in (int, float) or (type(v) is float and math.isnan(v)):
        return None
    return {"e": expr, "k": "v", "t": "int" if type(v) is int else "float", "v": repr(v)}


def values(exprs):
    out = []
    for e in exprs:
        c = oracle(e)
        assert c is not None, "oracle cannot judge %r" % e
        out.append(c)
    return out


def errors(pairs):
    return [{"e": e, "k": "x", "x": x} for e, x in pairs]


def fuzz(n, seed):
    rnd = random.Random(seed)
    def num():
        r = rnd.random()
        if r < .5:
            return str(rnd.choice([0, 1, 2, 3, 4, 5, 7, 9, 10, 12, 20, 99, 100, 255, 1000]))
        if r < .8:
            return rnd.choice(["0.5", "1.5", "2.25", ".5", "3.", "0.1", "7.75", "10.0", "0.0"])
        return rnd.choice(["1e2", "2e-2", "1.5e1", "5E0", "1e-1"])
    def unary_num():
        s = num()
        for _ in range(rnd.choice([0, 0, 0, 1, 1, 2])):
            s = rnd.choice("+-") + s
        return s
    def expr(depth):
        if depth == 0 or rnd.random() < .25:
            return unary_num()
        op = rnd.choice(["+", "-", "*", "/", "//", "%", "**", "+", "-", "*"])
        left = expr(depth - 1)
        right = rnd.choice(["2", "3", "0", "-1", "-2", "0.5", "4"]) if op == "**" else expr(depth - 1)
        s = left + rnd.choice(["", " "]) + op + rnd.choice(["", " "]) + right
        if rnd.random() < .45:
            s = "(" + s + ")"
        if rnd.random() < .12:
            s = rnd.choice("+-") + s
        return s
    out, seen = [], set()
    while len(out) < n:
        e = expr(rnd.randint(1, 4))
        if e in seen:
            continue
        seen.add(e)
        c = oracle(e)
        if c is not None:
            out.append(c)
    return out


if __name__ == "__main__":
    vis = values(VISIBLE_VALUES) + errors(VISIBLE_ERRORS)
    hid = values(HIDDEN_VALUES) + errors(HIDDEN_ERRORS) + fuzz(1500, 20261207)
    json.dump(vis, open("visible.json", "w"))
    json.dump(hid, open("hidden.json", "w"))
    print(len(vis), "visible,", len(hid), "hidden")
