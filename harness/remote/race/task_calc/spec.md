Write a Python 3 module `calc.py` (standard library only) that exposes one function:

    def evaluate(expr: str)

It evaluates an arithmetic expression given as a string and returns the number.

Grammar and meaning. Everything behaves exactly like Python evaluating the same text, for these operators only:

- Binary operators `+ - * / // % **` and parentheses `( )`.
- Unary `+` and `-`, which may be repeated (`--3`, `+-+3`) and may appear anywhere an operand can, including to the right of `**` (`2**-1`).
- Precedence and associativity are Python's: `**` binds tighter than the unary operator on its left (`-2**2` is `-4`) and is right-associative (`2**3**2` is `512`); then unary; then `* / // %`; then `+ -`; all left-associative except `**`.
- Number literals: ASCII decimal digits with an optional fraction and an optional exponent: `7`, `3.14`, `.5`, `5.`, `1e3`, `2.5E-2`. An integer literal gives an `int`, anything with a `.` or an exponent gives a `float`. No underscores, no hex/octal/binary, no complex `j`, no non-ASCII digits, no names.
- Whitespace (spaces and tabs) may appear between tokens and is otherwise ignored.
- Result types and values are exactly Python's: `7/2` is `3.5`, `4/2` is `2.0`, `2**10` is the `int` `1024`, `2**-1` is `0.5`, `-7//2` is `-4`, `-7%3` is `2`, and floats follow IEEE rules, including `-0.0`, `inf` from overflow, and results that must be bit-identical to Python's.

Errors:

- Any text that is not a valid expression under the rules above (empty or blank, a dangling operator, unbalanced parentheses, two numbers in a row, an unknown character, a bad number such as `1.2.3`, `1e`, `0x10`, `1_000`, `1j`) must raise `ValueError`.
- Division, floor division or modulo by zero (int or float zero) and `0` raised to a negative power must raise `ZeroDivisionError`.

Hard rules:

- Do not call `eval`, `exec`, `compile`, `ast`, `__import__`, `open` or `input`, and do not import anything that evaluates code. You must tokenise and parse the text yourself.
- Allowed imports: `math, re, decimal, fractions, operator, functools, itertools, string, typing, dataclasses, enum, collections`.
- Very large exponents are not tested; do not worry about speed beyond a few milliseconds per expression.

Reply with exactly one fenced ```python code block holding the complete contents of `calc.py`, and nothing else that matters.
