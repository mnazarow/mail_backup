"""Ограниченные арифметические формулы над готовыми числовыми показателями отчёта."""

from __future__ import annotations

import re
from decimal import Decimal, DecimalException, localcontext
from operator import add, mul, sub, truediv

from .errors import ValidationError

_TOKEN = re.compile(r"[a-z][a-z0-9_]*|[0-9]+(?:\.[0-9]+)?|[()+*/-]")
_OPS = {"+": add, "-": sub, "*": mul, "/": truediv}
_PRIORITY = {"+": 1, "-": 1, "*": 2, "/": 2, "neg": 3}


def compile_formula(source, metrics):
    """Разбор в обратную польскую запись. Имена и операции заданы закрытым списком."""
    invalid = "Формула KPI допускает показатели отчёта, числа с точкой, скобки и операции + − * /."
    if not isinstance(source, str) or len(source) > 256 or not source.isprintable():
        raise ValidationError(invalid)
    source = source.strip()
    if not source:
        return None
    output: list = []
    operators: list[str] = []
    expect_value = True
    pos = depth = count = 0
    while pos < len(source):
        if source[pos] == " ":
            pos += 1
            continue
        match = _TOKEN.match(source, pos)
        count += 1
        if match is None or count > 64:
            raise ValidationError(invalid)
        token, pos = match.group(), match.end()
        if expect_value:
            if token == "(":
                depth += 1
                if depth > 12:
                    raise ValidationError(invalid)
                operators.append(token)
            elif token == "-":
                operators.append("neg")
            elif token in metrics or token[0].isdigit():
                output.append(token if token in metrics else Decimal(token))
                expect_value = False
            else:
                raise ValidationError(invalid)
        elif token == ")" and depth:
            while operators[-1] != "(":
                output.append(operators.pop())
            operators.pop()
            depth -= 1
        elif token in _OPS:
            while operators and _PRIORITY.get(operators[-1], 0) >= _PRIORITY[token]:
                output.append(operators.pop())
            operators.append(token)
            expect_value = True
        else:
            raise ValidationError(invalid)
    if expect_value or depth:
        raise ValidationError(invalid)
    output.extend(reversed(operators))

    def evaluate(values):
        stack: list[Decimal] = []
        try:
            with localcontext() as ctx:
                ctx.prec, ctx.Emax, ctx.Emin = 32, 100, -100
                for t in output:
                    if isinstance(t, Decimal):
                        stack.append(t)
                    elif t == "neg":
                        stack[-1] = -stack[-1]
                    elif t in _OPS:
                        right, left = stack.pop(), stack.pop()
                        stack.append(_OPS[t](left, right))
                    elif values[t] is None:
                        return None
                    else:
                        stack.append(Decimal(str(values[t])))
                return float(round(stack[0], 4)) if abs(stack[0]) <= Decimal("1e24") else None
        except DecimalException:
            return None

    return evaluate
