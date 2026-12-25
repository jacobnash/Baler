"""Axon -> console Python, for the console's "From Axon" help.

    to_python('readAll(ahu and siteRef==@s1).size')
    -> {"python": 'len(read_all("ahu and siteRef==@s1"))', "status": "converted", "unmapped": []}

Axon reads a filter as an ordinary expression (readAll(ahu and siteRef==@x)),
so this parses every argument as an expression and turns the first argument of
read/readAll back into filter text. Dot calls (`x.f(y)` is `f(x, y)`, `x.f` is
`f(x)`), `->`, dates, ranges, numbers with units, lists, dicts, lambdas and
do-blocks are understood. Functions map onto the console API (read_all, read,
his_read, rollup, his_write) or plain Python; anything else is left as a call
of the same name and listed in `unmapped`, with a comment above the code: a
"partial" conversion is a draft for a person to finish, never a silent guess.

Not reproduced: Axon's null handling in arithmetic and comparisons (see
baler.axon_convert's notes), and folds without a pandas equivalent here
(delta, durTrue, ...) - they come out unmapped.
"""

from __future__ import annotations

import json
import keyword
import re

_TOKEN = re.compile(r"""
    (?P<COMMENT>//[^\n]*|/\*.*?\*/)
  | (?P<NL>\n)
  | (?P<WS>[ \t\r]+)
  | (?P<DATE>\d{4}-\d{2}(?:-\d{2})?(?![\d:]))
  | (?P<TIME>\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)
  | (?P<NUM>\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?(?P<unit>[A-Za-z%°$µ²³_/][A-Za-z0-9%°$µ²³_/]*)?)
  | (?P<REF>@[A-Za-z0-9_:\-.~]+)
  | (?P<URI>`[^`]*`)
  | (?P<STR>"(?:[^"\\]|\\.)*")
  | (?P<SYM>\^[A-Za-z_][A-Za-z0-9_.:\-]*)
  | (?P<OP>\.\.|=>|->|\?:|==|!=|<=>|<=|>=|[-+*/%()\[\]{},:;.<>=!])
  | (?P<NAME>[A-Za-z_][A-Za-z0-9_]*)
""", re.VERBOSE | re.DOTALL)

KEYWORDS = {"and", "or", "not", "if", "else", "do", "end", "true", "false", "null", "return", "try", "catch",
            "throw", "defcomp"}


class AxonError(Exception):
    pass


def _tokens(src: str) -> list[tuple[str, str]]:
    out, i = [], 0
    while i < len(src):
        m = _TOKEN.match(src, i)
        if not m:
            raise AxonError(f"unexpected {src[i]!r}")
        i = m.end()
        kind = m.lastgroup if m.lastgroup != "unit" else "NUM"
        if kind == "NUM" or m.group("NUM"):
            kind = "NUM"
        if kind in ("WS", "COMMENT"):
            continue
        text = m.group()
        if kind == "NAME" and text in KEYWORDS:
            kind = text
        out.append((kind, text))
    out.append(("EOF", ""))
    return out


# AST: tuples. ("num", text) ("str", value) ("ref", id) ("date", text) ("time", text) ("uri", text)
# ("bool", b) ("null",) ("name", id) ("list", [..]) ("dict", [(k, v)]) ("range", a, b) ("bin", op, a, b)
# ("not", a) ("neg", a) ("deref", a, name) ("index", a, i) ("call", fname, [args]) ("callv", expr, [args])
# ("if", c, a, b) ("lambda", [params], body) ("do", [stmts]) ("def", name, expr) ("return", e)

_PREC = {"?:": 0.5, "or": 1, "and": 2, "==": 3, "!=": 3, "<": 3, ">": 3, "<=": 3, ">=": 3, "<=>": 3, "..": 4,
         "+": 5, "-": 5, "*": 6, "/": 6, "%": 6}


class _Parser:
    def __init__(self, src: str):
        self.t, self.i, self.depth = _tokens(src), 0, 0

    def peek(self, k=0):
        j, n = self.i, 0
        while True:
            if self.t[j][0] == "NL" and self.depth > 0:
                j += 1
                continue
            if n == k:
                return self.t[j]
            j, n = j + 1, n + 1

    def next(self):
        while self.t[self.i][0] == "NL" and self.depth > 0:
            self.i += 1
        tok = self.t[self.i]
        self.i += 1
        return tok

    def skip_nl(self):
        while self.t[self.i][0] in ("NL",) or self.t[self.i] == ("OP", ";"):
            self.i += 1

    def expect(self, text):
        tok = self.next()
        if tok[1] != text:
            raise AxonError(f"expected {text!r}, got {tok[1]!r}")
        return tok

    def is_(self, text):
        return self.peek()[1] == text and self.peek()[0] != "STR"

    def program(self):
        self.skip_nl()
        stmts = []
        while self.peek()[0] != "EOF":
            stmts.append(self.stmt())
            self.skip_nl()
        if not stmts:
            raise AxonError("empty")
        return stmts[0] if len(stmts) == 1 and stmts[0][0] not in ("def", "return") else ("do", stmts)

    def stmt(self):
        k, v = self.peek()
        if k == "NAME" and self.peek(1) == ("OP", ":"):
            self.next()
            self.next()
            return ("def", v, self.expr())
        if k == "return":
            self.next()
            return ("return", self.expr())
        if k in ("try", "throw", "defcomp"):
            raise AxonError(f"{k} is not supported")
        return self.expr()

    def expr(self, min_prec=0):
        left = self.unary()
        while True:
            k, v = self.peek()
            if k in ("and", "or"):
                op = k
            elif k == "OP" and v in _PREC:
                op = v
            else:
                return left
            p = _PREC[op]
            if p < min_prec:
                return left
            self.next()
            right = self.expr(p + 1)
            left = ("range", left, right) if op == ".." else ("bin", op, left, right)

    def unary(self):
        k, v = self.peek()
        if k == "not":
            self.next()
            return ("not", self.unary())
        if v == "-" and k == "OP":
            self.next()
            return ("neg", self.unary())
        return self.postfix(self.primary())

    def args(self):
        self.expect("(")
        self.depth += 1
        out = []
        while not self.is_(")"):
            out.append(self.lambda_or_expr())
            if self.is_(","):
                self.next()
        self.depth -= 1
        self.expect(")")
        return out

    def postfix(self, node):
        while True:
            k, v = self.peek()
            if v == "(" and k == "OP":
                a = self.args()
                node = ("call", node[1], a) if node[0] == "name" else ("callv", node, a)
            elif v == "." and k == "OP":
                self.next()
                name = self.next()
                if name[0] != "NAME":
                    raise AxonError(f"expected a function after '.', got {name[1]!r}")
                a = self.args() if self.peek() == ("OP", "(") else []
                if self.peek()[0] == "NAME" and self.peek(1) == ("OP", "=>"):  # trailing lambda
                    a.append(self.lambda_or_expr())
                node = ("call", name[1], [node] + a)
            elif v == "->" and k == "OP":
                self.next()
                node = ("deref", node, self.next()[1])
            elif v == "[" and k == "OP":
                self.next()
                self.depth += 1
                idx = self.expr()
                self.depth -= 1
                self.expect("]")
                node = ("index", node, idx)
            else:
                return node

    def lambda_or_expr(self):
        k, _ = self.peek()
        if k == "NAME" and self.peek(1) == ("OP", "=>"):
            p = self.next()[1]
            self.next()
            return ("lambda", [p], self.body())
        if self.peek() == ("OP", "(") and self._parens_lambda():
            self.next()
            ps = []
            while not self.is_(")"):
                ps.append(self.next()[1])
                if self.is_(","):
                    self.next()
            self.expect(")")
            self.expect("=>")
            return ("lambda", ps, self.body())
        return self.expr()

    def _parens_lambda(self):
        j, d = 0, 0
        while True:
            k, v = self.peek(j)
            if k == "EOF":
                return False
            if v == "(":
                d += 1
            elif v == ")":
                d -= 1
                if d == 0:
                    return self.peek(j + 1) == ("OP", "=>")
            j += 1

    def body(self):
        return self.do_block() if self.peek()[0] == "do" else self.expr()

    def do_block(self):
        self.expect("do")
        saved, self.depth = self.depth, 0
        stmts = []
        self.skip_nl()
        while self.peek()[0] != "end":
            if self.peek()[0] == "EOF":
                raise AxonError("missing 'end'")
            stmts.append(self.stmt())
            self.skip_nl()
        self.next()
        self.depth = saved
        return ("do", stmts)

    def primary(self):
        k, v = self.next()
        if k == "NUM":
            return ("num", v)
        if k == "STR":
            return ("str", json.loads(v.replace("\\$", "$")))
        if k == "REF":
            return ("ref", v[1:])
        if k == "DATE":
            return ("date", v)
        if k == "TIME":
            return ("time", v)
        if k == "URI":
            return ("uri", v[1:-1])
        if k == "SYM":
            return ("str", v[1:])
        if k in ("true", "false"):
            return ("bool", k == "true")
        if k == "null":
            return ("null",)
        if k == "NAME":
            if self.peek() == ("OP", "=>"):
                self.next()
                return ("lambda", [v], self.body())
            return ("name", v)
        if k == "do":
            self.i -= 1
            return self.do_block()
        if k == "if":
            self.expect("(")
            self.depth += 1
            c = self.expr()
            self.depth -= 1
            self.expect(")")
            a = self.body()
            save = self.i
            self.skip_nl()
            if self.peek()[0] == "else":
                self.next()
                return ("if", c, a, self.body())
            self.i = save
            return ("if", c, a, ("null",))
        if v == "(" and k == "OP":
            self.i -= 1
            if self._parens_lambda():
                return self.lambda_or_expr()
            self.next()
            self.depth += 1
            e = self.expr()
            self.depth -= 1
            self.expect(")")
            return e
        if v == "[" and k == "OP":
            self.depth += 1
            items = []
            while not self.is_("]"):
                items.append(self.lambda_or_expr())
                if self.is_(","):
                    self.next()
            self.depth -= 1
            self.expect("]")
            return ("list", items)
        if v == "{" and k == "OP":
            self.depth += 1
            items = []
            while not self.is_("}"):
                neg = self.is_("-")
                if neg:
                    self.next()
                name = self.next()
                key = json.loads(name[1]) if name[0] == "STR" else name[1]
                if self.is_(":"):
                    self.next()
                    items.append((key, self.lambda_or_expr()))
                else:
                    items.append((key, ("remove",) if neg else ("bool", True)))
                if self.is_(","):
                    self.next()
            self.depth -= 1
            self.expect("}")
            return ("dict", items)
        raise AxonError(f"unexpected {v!r}")


# ------------------------------------------------------------------ codegen

_FOLDS = {"avg": "mean", "mean": "mean", "max": "max", "min": "min", "sum": "sum", "count": "count",
          "first": "first", "last": "last"}
_UNITS = {"hr": "h", "h": "h", "min": "min", "mins": "min", "s": "s", "sec": "s", "day": "D", "days": "D",
          "d": "D", "wk": "7D", "week": "7D", "mo": "MS", "month": "MS", "yr": "YS", "year": "YS", "ms": "ms"}
_SPANS = {"today", "yesterday", "thisWeek", "lastWeek", "thisMonth", "lastMonth", "thisYear", "lastYear",
          "pastWeek", "pastMonth", "pastYear"}


def _num(text: str) -> tuple[str, str | None]:
    m = re.match(r"([\d_]+(?:\.\d+)?(?:[eE][+-]?\d+)?)(.*)", text)
    return m.group(1).replace("_", ""), (m.group(2) or None)


def _pyname(n: str) -> str:
    return n + "_" if keyword.iskeyword(n) else n


class _Gen:
    def __init__(self):
        self.unmapped: list[str] = []
        self.helpers: list[str] = []
        self.n = 0

    # -- filters -----------------------------------------------------------
    def filt(self, e) -> str:
        t = e[0]
        if t == "name":
            return e[1]
        if t == "deref":
            return f"{self.filt(e[1])}->{e[2]}"
        if t == "not":
            return f"not {self.filt(e[1])}"
        if t == "bin" and e[1] in ("and", "or"):
            return f"({self.filt(e[2])} {e[1]} {self.filt(e[3])})" if e[1] == "or" else \
                f"{self.filt(e[2])} and {self.filt(e[3])}"
        if t == "bin" and e[1] in ("==", "!=", "<", ">", "<=", ">="):
            return f"{self.filt(e[2])} {e[1]} {self.lit(e[3])}"
        raise AxonError("not a filter")

    def lit(self, e) -> str:
        t = e[0]
        if t == "num":
            return e[1]
        if t == "str":
            return json.dumps(e[1], ensure_ascii=False)
        if t == "ref":
            return "@" + e[1]
        if t in ("date", "time"):
            return e[1]
        if t == "bool":
            return "true" if e[1] else "false"
        if t == "neg" and e[1][0] == "num":
            return "-" + e[1][1]
        raise AxonError("a filter compares a tag with a literal")

    def filter_arg(self, e) -> str:
        if e[0] == "str":  # parseFilter-style string, or a filter already quoted
            return json.dumps(e[1], ensure_ascii=False)
        try:
            return json.dumps(self.filt(e), ensure_ascii=False)
        except AxonError:
            return f"str({self.x(e)})"  # a filter built at run time: pass it through

    def span(self, e) -> str:
        t = e[0]
        if t == "date":
            return json.dumps(e[1])
        if t == "range" and e[1][0] == "date" and e[2][0] == "date":
            return json.dumps(f"{e[1][1]}..{e[2][1]}")
        if t == "name" and e[1] in _SPANS:
            return json.dumps(e[1])
        if t == "call" and e[1] in _SPANS and not e[2]:
            return json.dumps(e[1])
        if t == "str":
            return json.dumps(e[1])
        return self.x(e)

    def interval(self, e) -> str:
        if e[0] == "num":
            n, u = _num(e[1])
            if u and u in _UNITS:
                code = _UNITS[u]
                if code == "7D":
                    return json.dumps(f"{int(float(n)) * 7}D")
                return json.dumps(f"{n}{code}")
        return self.x(e)

    # -- calls -------------------------------------------------------------
    def call(self, f: str, a: list) -> str:
        x = self.x
        if f == "readAll" and a:
            return f"read_all({self.filter_arg(a[0])})"
        if f == "read" and a:
            return f"read({self.filter_arg(a[0])})"
        if f == "readById" and a:
            return f'read("id==@" + {x(a[0])})' if a[0][0] != "ref" else f'read({json.dumps("id==@" + a[0][1])})'
        if f == "hisRead" and len(a) >= 2:
            return f"his_read({x(a[0])}, {self.span(a[1])})"
        if f == "hisRollup" and len(a) == 3:
            fold = a[1][1] if a[1][0] == "name" else None
            if fold in _FOLDS:
                return f"rollup({x(a[0])}, {self.interval(a[2])}, {json.dumps(_FOLDS[fold])})"
        if f == "readCount" and a:
            return f"len(read_all({self.filter_arg(a[0])}))"
        if f == "readByIds" and a:
            return f'[read("id==@" + i) for i in {x(a[0])}]'
        if f == "fold" and len(a) == 2 and a[1][0] == "name" and a[1][1] in _FOLDS:
            return {"mean": "(sum({0}) / len({0}))", "max": "max({0})", "min": "min({0})", "sum": "sum({0})",
                    "count": "len({0})", "first": "_rows({0})[0]", "last": "_rows({0})[-1]"}[_FOLDS[a[1][1]]].format(x(a[0]))
        if f == "hisWrite" and len(a) >= 2:
            return f"his_write({x(a[1])}, {x(a[0])})"
        simple = {"size": "len({0})", "isEmpty": "(len({0}) == 0)", "first": "_rows({0})[0]", "last": "_rows({0})[-1]",
                  "sort": "sorted(_rows({0}))", "abs": "abs({0})", "toStr": "str({0})", "parseNumber": "float({0})",
                  "parseInt": "int({0})", "parseFloat": "float({0})", "upper": "{0}.upper()",
                  "lower": "{0}.lower()", "trim": "{0}.strip()", "echo": "print({0})", "dis": '{0}["dis"]',
                  "names": "list({0})", "keys": "list({0})", "vals": "list({0}.values())", "toGrid": "pd.DataFrame({0})",
                  "unique": "list(dict.fromkeys({0}))", "sqrt": "np.sqrt({0})", "floor": "np.floor({0})",
                  "ceil": "np.ceil({0})", "isNull": "({0} is None)", "isNumber": "isinstance({0}, (int, float))",
                  "isStr": "isinstance({0}, str)", "isList": "isinstance({0}, list)", "isDict": "isinstance({0}, dict)",
                  "reverse": "list(reversed({0}))", "isOdd": "({0} % 2 == 1)", "isEven": "({0} % 2 == 0)", "negate": "(-{0})", "toDict": "dict({0})", "isNaN": "np.isnan({0})", "today": "pd.Timestamp.today().date()",
                  "now": "pd.Timestamp.now(tz=TZ)", "sum": "sum({0})", "avg": "(sum({0}) / len({0}))",
                  "count": "len({0})", "max": "max({0})", "min": "min({0})", "toList": "list({0})",
                  "colNames": "list({0}.columns)", "rows": "list({0}.itertuples())", "nan": "float('nan')",
                  "posInf": "float('inf')", "negInf": "float('-inf')", "pi": "np.pi"}
        two = {"get": "_get({0}, {1})", "has": "({1} in {0})", "missing": "({1} not in {0})",
               "contains": "({1} in {0})", "startsWith": "{0}.startswith({1})", "endsWith": "{0}.endswith({1})",
               "split": "{0}.split({1})", "index": "{0}.index({1})", "keepCols": "{0}[{1}]",
               "removeCols": "{0}.drop(columns={1})", "removeCol": "{0}.drop(columns=[{1}])", "pow": "({0} ** {1})",
               "add": "{0} + [{1}]", "concat": "{1}.join(map(str, {0}))", "map": "[{1}(v) for v in _rows({0})]",
               "findAll": "[v for v in _rows({0}) if {1}(v)]", "find": "next((v for v in _rows({0}) if {1}(v)), None)",
               "any": "any({1}(v) for v in _rows({0}))", "all": "all({1}(v) for v in _rows({0}))",
               "each": "[{1}(v) for v in _rows({0})]", "sortr": "sorted({0}, reverse=True)", "col": "{0}[{1}]", "limit": "{0}[:{1}]", "take": "{0}[:{1}]", "skip": "{0}[{1}:]",
               "min": "min({0}, {1})", "max": "max({0}, {1})", "format": "format({0}, {1})", "round": "round({0}, {1})",
               "addAll": "{0} + {1}", "removeMarker": "{{k: v for k, v in {0}.items() if k != {1}}}"}
        three = {"replace": "{0}.replace({1}, {2})", "fold": "functools.reduce({2}, {0}, {1})",
                 "set": "{{**{0}, {1}: {2}}}"}
        args = [x(v) for v in a]
        if f == "round" and len(args) == 1:
            return f"round({args[0]})"
        if f == "sort" and len(args) == 2:
            return f"sorted(_rows({args[0]}), key=functools.cmp_to_key({args[1]}))"
        table = {1: simple, 2: two, 3: three}.get(len(args), {})
        if f in table:
            return table[f].format(*args)
        if f in simple and len(args) == 0 and "{0}" not in simple[f]:
            return simple[f]
        if f not in self.unmapped:
            self.unmapped.append(f)
        return f"{_pyname(f)}({', '.join(args)})"

    # -- expressions -------------------------------------------------------
    def x(self, e) -> str:
        t = e[0]
        if t == "num":
            n, u = _num(e[1])
            if u and u in _UNITS:
                return f"pd.Timedelta({json.dumps(n + _UNITS[u])})" if _UNITS[u] not in ("MS", "YS", "7D") else \
                    f"pd.Timedelta({json.dumps(str(float(n) * 7) + 'D')})" if _UNITS[u] == "7D" else n
            return n
        if t == "str":
            return json.dumps(e[1], ensure_ascii=False)
        if t in ("ref", "uri", "time"):
            return json.dumps(e[1])
        if t == "date":
            return f"pd.Timestamp({json.dumps(e[1])}).date()" if len(e[1]) == 10 else json.dumps(e[1])
        if t == "bool":
            return str(e[1])
        if t == "null":
            return "None"
        if t == "name":
            if e[1] in _SPANS:
                return json.dumps(e[1])
            return _pyname(e[1])
        if t == "list":
            return "[" + ", ".join(self.x(v) for v in e[1]) + "]"
        if t == "dict":
            return "{" + ", ".join(f"{json.dumps(k)}: {self.x(v)}" for k, v in e[1]) + "}"
        if t == "remove":
            return "None"
        if t == "range":
            return f"({self.x(e[1])}, {self.x(e[2])})"
        if t == "bin":
            op = {"and": "and", "or": "or"}.get(e[1], e[1])
            if op == "?:":
                a, b = self.x(e[2]), self.x(e[3])
                return f"({a} if {a} is not None else {b})"
            if op == "<=>":
                a, b = self.x(e[2]), self.x(e[3])
                return f"(({a} > {b}) - ({a} < {b}))"
            return f"({self.x(e[2])} {op} {self.x(e[3])})"
        if t == "not":
            return f"(not {self.x(e[1])})"
        if t == "neg":
            return f"(-{self.x(e[1])})"
        if t == "deref":
            return f"{self.x(e[1])}[{json.dumps(e[2])}]"
        if t == "index":
            if e[2][0] == "range":  # Axon ranges are inclusive
                return f"{self.x(e[1])}[{self.x(e[2][1])}:{self.x(e[2][2])} + 1]"
            return f"{self.x(e[1])}[{self.x(e[2])}]"
        if t == "call":
            return self.call(e[1], e[2])
        if t == "callv":
            return f"{self.x(e[1])}({', '.join(self.x(v) for v in e[2])})"
        if t == "if":
            return f"({self.x(e[2])} if {self.x(e[1])} else {self.x(e[3])})"
        if t == "lambda":
            if e[2][0] == "do":
                return self.helper(e[1], e[2][1])
            return f"(lambda {', '.join(_pyname(p) for p in e[1])}: {self.x(e[2])})"
        if t == "do":
            return self.helper([], e[1]) + "()"
        if t in ("def", "return"):
            raise AxonError(f"{t} inside an expression")
        raise AxonError(f"can't convert {t}")

    def stmts(self, body: list, indent: str, final: str) -> list[str]:
        out = []
        for i, s in enumerate(body):
            last = i == len(body) - 1
            if s[0] == "def":
                out.append(f"{indent}{_pyname(s[1])} = {self.x(s[2])}")
                if last:
                    out.append(f"{indent}{final}{_pyname(s[1])}" if final else f"{indent}{_pyname(s[1])}")
            elif s[0] == "return":
                out.append(f"{indent}return {self.x(s[1])}")
            else:
                out.append(f"{indent}{final if last else ''}{self.x(s)}")
        return out

    def helper(self, params: list, body: list) -> str:
        self.n += 1
        name = f"_f{self.n}"
        lines = [f"def {name}({', '.join(_pyname(p) for p in params)}):"] + self.stmts(body, "    ", "return ")
        self.helpers.append("\n".join(lines))
        return name


def to_python(axon: str) -> dict:
    """{"python", "status": converted | partial | failed, "unmapped": [...], "error"}."""
    try:
        tree = _Parser(axon).program()
        g = _Gen()
        body = g.stmts(tree[1], "", "") if tree[0] == "do" else [g.x(tree)]
    except (AxonError, RecursionError, json.JSONDecodeError, IndexError) as exc:
        return {"python": "", "status": "failed", "unmapped": [], "error": str(exc)}
    code = "\n\n".join(g.helpers + ["\n".join(body)])
    head = []
    if g.unmapped:
        head.append(f"# AXON: no console equivalent yet for {', '.join(g.unmapped)}(): finish by hand")
    if "functools." in code:
        head.append("import functools")
    if "_rows(" in code:  # a grid (DataFrame) iterates its column names: Axon iterates its rows
        head.append('def _rows(g): return g.to_dict("records") if hasattr(g, "columns") else list(g)')
    if "_get(" in code:
        head.append("def _get(x, k): return x.get(k) if isinstance(x, dict) else x[k]")
    if "TZ" in code:
        head.append('TZ = "UTC"  # the site\'s timezone')
    return {"python": "\n".join(head + [code]), "status": "partial" if g.unmapped else "converted",
            "unmapped": g.unmapped, "error": None}


# Axon functions that are never console Python: code that calls one (and doesn't define it) was written in Axon
AXON_ONLY = {"readAll", "readById", "readByIds", "readCount", "hisRead", "hisRollup", "hisWrite"}

# What translated Axon may use and still run without a person reading it first: console functions that only read,
# builtins that can't reach anything, and attributes that read or compute. Anything else (a write, a file, getattr,
# a dunder, a call of a subscript or of a conditional, an import other than functools) makes it a draft to check.
# Adding to these lists can reopen what reads_only closes: never add a name or attribute that returns a callable or
# looks up functions by name (pandas agg, apply, pipe, transform, resample; getattr; a module), or does I/O.
READ_ONLY = {"read_all", "read", "his_read", "rollup", "convert", "energy", "energy_daily", "degree_days",
             "last_before", "value_before", "hunting", "short_cycling", "help"}
SAFE_BUILTINS = {"len", "sum", "min", "max", "abs", "round", "sorted", "list", "dict", "str", "int", "float", "bool",
                 "any", "all", "reversed", "isinstance", "format", "print", "range", "enumerate", "zip", "tuple",
                 "set", "next", "map", "filter", "True", "False", "None"}
SAFE_MODULES = {"pd", "np", "functools"}
SAFE_ATTRS = {
    # str
    "upper", "lower", "strip", "startswith", "endswith", "split", "index", "replace", "join",
    # dict / list
    "items", "values", "keys", "get",
    # pandas, numpy: reading and computing only (no to_* but to_dict, no I/O, nothing in place)
    "DataFrame", "Series", "Timestamp", "Timedelta", "today", "now", "date", "columns", "iloc", "loc", "to_dict",
    "itertuples", "drop", "head", "tail", "mean", "max", "min", "sum", "count", "first", "last", "dropna", "sqrt", "floor", "ceil", "isnan", "pi", "nan", "abs", "round", "shape", "size", "empty",
    "reduce", "cmp_to_key",
}


def _bound(tree) -> set[str]:
    """Every name the code binds itself: assignments, loop and comprehension targets, function and lambda
    parameters, function and class names, import aliases."""
    import ast

    out = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))}
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(n.name)
        elif isinstance(n, ast.arg):
            out.add(n.arg)
        elif isinstance(n, (ast.Import, ast.ImportFrom)):
            out |= {(a.asname or a.name).split(".")[0] for a in n.names}
    return out


# the helpers to_python itself writes, by their exact text: callable by name in a translation that only reads
_HELPERS = {
    "_rows": 'def _rows(g): return g.to_dict("records") if hasattr(g, "columns") else list(g)',
    "_get": "def _get(x, k): return x.get(k) if isinstance(x, dict) else x[k]",
}


def reads_only(python: str) -> bool:
    """True only when the translated code is proved to read: default-deny on structure as well as names.
    - every name loaded is a read-only console function, a safe builtin, pd/np/functools, a translator helper by
      its exact text, or a variable the code assigns itself (never one of the trusted names rebound);
    - every call is of a read-only function, a safe builtin or a translator helper by plain name, or of a safe
      attribute (SAFE_ATTRS); never of a variable, a subscript, a call's result as a callee, a conditional, a
      lambda or anything else;
    - no lambda, walrus, def (but the translator's helpers), class, decorator, import (but `import functools`),
      global, try, with, del, star-args, attribute or subscript assignment, dunder.
    Anything else, or any doubt, is False: the translation is shown as a draft and not run."""
    import ast

    lines = python.split("\n")
    helpers = {name for name, text in _HELPERS.items() if text in lines}
    body = "\n".join(line for line in lines if line not in _HELPERS.values() and line != "import functools")
    if "import functools" in lines:
        helpers.add("functools")
    try:
        tree = ast.parse(body)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    callable_names = READ_ONLY | SAFE_BUILTINS | (helpers - {"functools"})
    trusted = callable_names | SAFE_MODULES | set(_HELPERS)
    import builtins

    from baler.single import console_ref

    # names a translation may never bind: every console name and builtin (bound later, a load before it would still
    # be the real one: `functools.reduce(derive_once, ...)` then `derive_once = 0`), and the trusted ones
    never_bind = set(console_ref.NAMES) | set(dir(builtins)) | trusted | {"functools"}
    for n in ast.walk(tree):
        if isinstance(n, (ast.Lambda, ast.NamedExpr, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                          ast.Import, ast.ImportFrom, ast.Global, ast.Nonlocal, ast.Await, ast.Yield,
                          ast.YieldFrom, ast.With, ast.AsyncWith, ast.Try, ast.Raise, ast.Delete, ast.Starred,
                          ast.AugAssign, ast.AnnAssign)):
            return False
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id in never_bind:
            return False

    def expr_ok(e, scope: frozenset) -> bool:
        """Every name in `e` is trusted or bound before it (`scope`); comprehension targets only inside their own
        comprehension; calls and attributes as the docstring says."""
        if isinstance(e, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            inner = scope
            for gen in e.generators:
                if not expr_ok(gen.iter, inner) or gen.is_async:
                    return False
                targets = [t for t in ast.walk(gen.target)]
                if not all(isinstance(t, (ast.Name, ast.Tuple, ast.List, ast.Store)) for t in targets):
                    return False
                inner = inner | {t.id for t in targets if isinstance(t, ast.Name)}
                if not all(expr_ok(c, inner) for c in gen.ifs):
                    return False
            parts = [e.key, e.value] if isinstance(e, ast.DictComp) else [e.elt]
            return all(expr_ok(x, inner) for x in parts)
        if isinstance(e, ast.Name):
            if e.id.startswith("__") or (e.id == "functools" and "functools" not in helpers) \
                    or (e.id in _HELPERS and e.id not in helpers):
                return False
            return e.id in trusted or e.id in scope
        if isinstance(e, ast.Attribute):
            if e.attr not in SAFE_ATTRS or not isinstance(e.ctx, ast.Load):
                return False
        elif isinstance(e, ast.Subscript):
            if not isinstance(e.ctx, ast.Load):
                return False
        elif isinstance(e, ast.Call):
            f = e.func
            if isinstance(f, ast.Name):
                if f.id not in callable_names:  # a variable, or anything not proved read-only
                    return False
            elif not isinstance(f, ast.Attribute):  # w[0](...), f()(...), (a if c else b)(...), (lambda: x)()
                return False
            if any(k.arg is None for k in e.keywords):
                return False
        return all(expr_ok(c, scope) for c in ast.iter_child_nodes(e)
                   if not isinstance(c, (ast.expr_context, ast.operator, ast.boolop, ast.unaryop, ast.cmpop)))

    scope: frozenset = frozenset()
    for stmt in tree.body:  # in order: a name is usable only after the statement that binds it
        if isinstance(stmt, ast.Expr):
            if not expr_ok(stmt.value, scope):
                return False
        elif isinstance(stmt, ast.Assign) and all(isinstance(t, ast.Name) for t in stmt.targets):
            if not expr_ok(stmt.value, scope):
                return False
            scope = scope | {t.id for t in stmt.targets}
        else:  # if, for, while, return, ...: not what a translation of a read is
            return False
    return True


def console_code(code: str) -> tuple[str, dict | None]:
    """What the console runs for `code`: (code, None) for Python; for a line of Axon (it isn't Python, or it calls
    readAll, hisRead, ... without binding them) that converts completely and only reads (reads_only), (its Python,
    {"axon", "python", "ran": True}). Axon that converts only partly, or whose Python could do anything but read,
    runs as typed and fails there, and the Python comes back as {"python", "status", "unmapped", "ran": False} for
    the error to offer. Only ever text in, text out: what runs goes through the console's one path, checks and
    limits, as typed code does."""
    import ast

    try:
        tree = ast.parse(code)
    except SyntaxError:
        tree = None
    except (ValueError, RecursionError, MemoryError):  # a null byte, too deep: not Python, and not for here
        return code, None
    if tree is not None:
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
        if not (used & AXON_ONLY) - _bound(tree):
            return code, None
    conv = to_python(code)
    if conv["status"] == "failed" or not conv["python"].strip():
        return code, None
    try:
        ast.parse(conv["python"])
    except (SyntaxError, ValueError, RecursionError):
        return code, None
    if conv["status"] == "converted" and reads_only(conv["python"]):
        return conv["python"], {"axon": code, "python": conv["python"], "ran": True}
    if conv["status"] == "converted":  # it may write, or do what can't be told: shown to check, never run unseen
        return code, {"python": conv["python"], "status": "converted", "unmapped": [], "ran": False,
                      "writes": True}
    if tree is None and any("_" in f for f in conv["unmapped"]):  # Python with a typo (read_all(...)), not Axon
        return code, None
    return code, {"python": conv["python"], "status": conv["status"], "unmapped": conv["unmapped"], "ran": False}
