"""Axon parser: a port of Haxall 4.0.6's src/core/axon/fan/parser/Parser.fan.

    Copyright (c) 2009, SkyFoundry LLC
    Licensed under the Academic Free License version 3.0
    (see HAXALL_LICENSE beside this file)

Same grammar, same three-token lookahead, same newline rules (a call's "("
or an index's "[" must be on the line of what it applies to; statements in
a do-block end at a newline or ";").  Differences from the Fantom original,
none of which change what parses:
  - closures are not bound to their outer function (scoping is the code
    generator's job), and functions are not named;
  - `defcomp` is rejected as in 4.0.5+;
  - nodes are baler.axon.syntax.Expr.

    parse(src)                    -> Expr       any expression
    parse_top(src)                -> Expr(func) a "(params) => body" function record's src
"""

from __future__ import annotations

from baler.axon.syntax import MARKER_LIT, E, Expr, Param
from baler.axon.tokenizer import AxonSyntaxError, Tokenizer
from baler.axon.values import NA, REMOVE, Number  # noqa: F401  (NA: re-export for callers)

_BINARY = {"==": "eq", "!=": "ne", "<=": "le", ">=": "ge", "<=>": "cmp"}


class Parser:
    def __init__(self, src: str, start_line: int = 0):
        self.start_line = start_line
        self.tz = Tokenizer(src, start_line)
        self.cur = self.peek = self.peek_peek = "eof"
        self.cur_val = self.peek_val = self.peek_peek_val = None
        self.cur_line = self.peek_line = self.peek_peek_line = 0
        self.nl = True
        self.in_axon_param = False
        self.consume()
        self.consume()
        self.consume()

    # -- entry points ------------------------------------------------------------
    def parse(self) -> Expr:
        if self.cur == "defcomp":
            raise self.err("defcomp is not longer supported")
        r = self.expr()
        self.verify_eof()
        return r

    def parse_top(self) -> Expr:
        """Old-style top-level function: '(params) => body'."""
        if self.cur == "defcomp":
            raise self.err("defcomp is not longer supported")
        line = self.cur_line
        if self.cur != "(":
            raise self.err("Expecting '(...) =>' top-level function")
        self.consume("(")
        params = self.params()
        if self.cur != "=>":
            raise self.err("Expecting '(...) =>' top-level function")
        self.consume("=>")
        fn = self.lambda_body(line, params)
        self.verify_eof()
        return fn

    def parse_pipeline(self) -> list[Expr]:
        acc = [self.expr()]
        while self.cur == "|":
            self.consume()
            acc.append(self.expr())
        self.verify_eof()
        return acc

    # -- expressions ------------------------------------------------------------
    def expr(self) -> Expr:
        if self.cur == "id":
            if self.peek == ":":
                return self.define()
            if self.peek == "=>":
                return self.lambda1()
        if self.cur == "do":
            return self.do_block()
        if self.cur == "if":
            return self.if_expr()
        if self.cur == "return":
            return self.return_expr()
        if self.cur == "throw":
            return self.throw_expr()
        if self.cur == "try":
            return self.try_catch_expr()
        return self.assign_expr()

    def do_block(self) -> Expr:
        line = self.cur_line
        self.consume("do")
        exprs = [self.expr()]
        while True:
            if self.cur == "end":
                self.consume()
                break
            if self.cur in ("else", "catch"):
                break
            if self.cur == "eof":
                raise self.err("Expecting 'end', not end of file")
            self.eos()
            if self.cur == "end":
                self.consume()
                break
            if self.cur in ("else", "catch"):
                break
            if self.cur == "eof":
                raise self.err("Expecting 'end', not end of file")
            exprs.append(self.expr())
        return E("block", line, exprs=exprs)

    def is_eos(self) -> bool:
        return self.cur == ";" or self.nl

    def eos(self):
        if self.cur == ";":
            self.consume()
            return
        if self.nl:
            return
        if self.cur == "?":
            raise self.ternary_err()
        raise self.err(f"Expecting newline or semicolon, not {self.cur_to_str()}")

    def define(self) -> Expr:
        line = self.cur_line
        name = self.consume_id("variable name")
        self.consume(":")
        return E("def", line, name=name, val=self.expr())

    def if_expr(self) -> Expr:
        line = self.cur_line
        self.consume()
        self.consume("(")
        cond = self.expr()
        self.consume(")")
        true_val = self.expr()
        false_val = None
        if self.cur == "else":
            self.consume()
            false_val = self.expr()
        return E("if", line, cond=cond, ifExpr=true_val, elseExpr=false_val)

    def return_expr(self) -> Expr:
        line = self.cur_line
        self.consume("return")
        if self.nl:
            raise self.err("return must be followed by expr on same line")
        return E("return", line, expr=self.expr())

    def throw_expr(self) -> Expr:
        line = self.cur_line
        self.consume("throw")
        if self.nl:
            raise self.err("throw must be followed by expr on same line")
        return E("throw", line, expr=self.expr())

    def try_catch_expr(self) -> Expr:
        line = self.cur_line
        self.consume("try")
        body = self.expr()
        self.consume("catch")
        err_var = None
        if self.cur == "(" and self.peek == "id" and self.peek_peek == ")":
            self.consume()
            err_var = self.consume_id("exception variable name")
            self.consume()
        catcher = self.expr()
        return E("try", line, tryExpr=body, errVarName=err_var, catchExpr=catcher)

    # -- collections -------------------------------------------------------------
    def list_(self) -> Expr:
        line = self.cur_line
        self.consume("[")
        if self.cur == "]":
            self.consume()
            return E("list", line, vals=[])
        acc = []
        while True:
            val = self.expr()
            if val.type == "def" or self.cur == ":":
                raise self.err("List cannot contain ':' pairs (use dict {key:val})")
            acc.append(val)
            if self.cur != ",":
                break
            self.consume()
            if self.cur == "]":
                break
        self.consume("]")
        return E("list", line, vals=acc)

    def dict_(self) -> Expr:
        line = self.cur_line
        self.consume("{")
        if self.cur == "}":
            self.consume()
            return E("dict", line, names=[], vals=[])
        names, vals = [], []
        while True:
            val = MARKER_LIT
            removed = False
            if self.cur == "-":
                self.consume()
                val, removed = E("literal", val=REMOVE), True
            if self.cur == "val" and isinstance(self.cur_val, str):
                name = self.cur_val
                self.consume()
            else:
                name = self.consume_id_or_keyword("dict tag name")
            names.append(name)
            if self.cur == ":":
                if removed:
                    raise self.err(f"Cannot have both - and val in dict: {name}")
                self.consume()
                val = self.expr()
            vals.append(val)
            if self.cur != ",":
                if self.cur != "}":
                    raise self.err(f"Expecting colon and value after {name!r} dict literal")
                break
            self.consume()
            if self.cur == "}":
                break
        self.consume("}")
        return E("dict", line, names=names, vals=vals)

    # -- operators ---------------------------------------------------------------
    def assign_expr(self) -> Expr:
        expr = self.cond_or_expr()
        if self.cur != "=":
            return expr
        line = self.cur_line
        self.consume()
        return E("assign", line, lhs=expr, rhs=self.expr())

    def cond_or_expr(self) -> Expr:
        expr = self.cond_and_expr()
        if self.cur != "or":
            return expr
        self.consume()
        return E("or", expr.line, lhs=expr, rhs=self.cond_or_expr())

    def cond_and_expr(self) -> Expr:
        expr = self.compare_expr()
        if self.cur != "and":
            return expr
        self.consume()
        return E("and", expr.line, lhs=expr, rhs=self.cond_and_expr())

    def compare_expr(self) -> Expr:
        expr = self.range_expr()
        c = self.cur
        if c in _BINARY or (c in ("<", ">") and not self.in_axon_param):
            self.consume()
            kind = _BINARY.get(c) or {"<": "lt", ">": "gt"}[c]
            return E(kind, expr.line, lhs=expr, rhs=self.range_expr())
        return expr

    def range_expr(self) -> Expr:
        expr = self.add_expr()
        if self.cur == "..":
            self.consume()
            expr = E("range", expr.line, start=expr, end=self.add_expr())
        return expr

    def add_expr(self) -> Expr:
        expr = self.mult_expr()
        while self.cur in ("+", "-"):
            kind = "add" if self.cur == "+" else "sub"
            self.consume()
            expr = E(kind, expr.line, lhs=expr, rhs=self.mult_expr())
        return expr

    def mult_expr(self) -> Expr:
        expr = self.unary_expr()
        while self.cur in ("*", "/"):
            kind = "mul" if self.cur == "*" else "div"
            self.consume()
            expr = E(kind, expr.line, lhs=expr, rhs=self.unary_expr())
        return expr

    def unary_expr(self) -> Expr:
        line = self.cur_line
        if self.cur == "-":
            self.consume()
            operand = self.term_expr()
            # Haxall folds a negated number literal into the literal
            if operand.type == "literal" and isinstance(operand.val, Number):
                return E("literal", line, val=Number(-operand.val.val, operand.val.unit))
            return E("neg", line, operand=operand)
        if self.cur == "not":
            self.consume()
            return E("not", line, operand=self.term_expr())
        return self.term_expr()

    def term_expr(self, start: Expr | None = None) -> Expr:
        expr = start or self.term_base()
        if self.in_axon_param and expr.type == "topName":
            return expr
        while True:
            if self.cur == "(" and not self.nl:
                expr = self.call(expr, False)
                continue
            if self.cur == "[" and not self.nl:
                expr = self.index(expr)
                continue
            if self.cur == ".":
                expr = self.call(expr, True)
                continue
            if self.cur == "->":
                expr = self.dict_get(expr)
                continue
            break
        return expr

    def term_base(self) -> Expr:
        line = self.cur_line
        c = self.cur
        if c == "(":
            return self.paren_expr()
        if c == "[":
            return self.list_()
        if c == "{":
            return self.dict_()
        if c == "val":
            return E("literal", line, val=self.consume_val())
        if c == "id":
            return self.term_id()
        if c == "typename":
            name = self.cur_val
            self.consume("typename")
            return E("topName", line, topName=name)
        if c == "true":
            self.consume()
            return E("literal", line, val=True)
        if c == "false":
            self.consume()
            return E("literal", line, val=False)
        if c == "null":
            self.consume()
            return E("literal", line, val=None)
        raise self.err(f"Unexpected token {self.cur_sym()}")

    def term_id(self) -> Expr:
        line = self.cur_line
        name = self.consume_id("name")
        var = E("var", line, name=name)
        if self.cur == "::":
            return self.qname(var, None)
        return var

    def qname(self, base: Expr, last_lib: str | None) -> Expr:
        self.consume("::")
        if self.cur == "typename":
            name = self.cur_val
            self.consume()
        else:
            name = self.consume_id_or_keyword("qname")
        libs = [last_lib] if last_lib else []
        while base.type != "var":
            if base.type == "dotCall" and base.fields.get("bareName"):
                libs.append(base.func.name)
                base = base.args[0]
                continue
            raise self.err("Invalid qname lib name")
        libs.append(base.name)
        return E("topName", base.line, topName=".".join(reversed(libs)) + "::" + name)

    def call(self, target: Expr, is_method: bool) -> Expr:
        line = self.cur_line
        args = [target] if is_method else []
        method = "?"
        if is_method:
            self.consume(".")
            method = self.consume_id_or_keyword("func name")
            if self.cur == "::":
                return self.qname(target, method)
            if self.cur != "(":
                bare = True
                if self.cur == "id" and self.peek == "=>":
                    bare = False
                    args.append(self.lambda1())
                return self.to_dot_call(method, args, bare, line)
        partials = 0
        if self.nl:
            raise self.err("opening call '(' paren cannot be on new line")
        self.consume("(")
        if self.cur != ")":
            while True:
                if self.cur == "_":
                    partials += 1
                    args.append(None)
                    self.consume()
                else:
                    args.append(self.expr())
                if self.cur == ")":
                    break
                self.consume(",")
        self.consume(")")
        # trailing lambda
        if not self.is_eos() and self.cur in ("id", "("):
            args.append(self.lambda_())
        if is_method:
            call = self.to_dot_call(method, args, False, line)
        elif _is_top_name_type(target):
            call = E("staticCall", line, func=target, args=args, funcName="<init>")
        else:
            call = E("call", line, func=target, args=args)
        if partials:
            return E("partialCall", line, func=call.func, args=call.args)
        return call

    def to_dot_call(self, method: str, args: list, bare: bool, line: int) -> Expr:
        if _is_top_name_type(args[0]):
            return E("staticCall", line, func=args[0], args=args[1:], funcName=method)
        return E("dotCall", line, func=E("var", line, name=method), args=args, bareName=bare)

    def index(self, target: Expr) -> Expr:
        line = self.cur_line
        self.consume("[")
        arg = self.expr()
        self.consume("]")
        return E("dotCall", line, func=E("var", line, name="get"), args=[target, arg], bareName=False)

    def dict_get(self, target: Expr) -> Expr:
        line = self.cur_line
        self.consume("->")
        name = self.consume_id("dict tag name")
        return E("trapCall", line, func=E("var", line, name="trap"), args=[target, E("literal", line, val=name)])

    # -- lambdas -----------------------------------------------------------------
    def lambda_(self) -> Expr:
        if self.cur == "id":
            return self.lambda1()
        if self.cur == "(":
            expr = self.paren_expr()
            if expr.type == "func":
                return expr
        raise self.err("Expecting lambda expr")

    def lambda1(self) -> Expr:
        line = self.cur_line
        params = [Param(self.consume_id("func parameter name"))]
        self.consume("=>")
        return self.lambda_body(line, params)

    def paren_expr(self) -> Expr:
        line = self.cur_line
        self.consume("(")
        if self.cur == ")" and self.peek == "=>":
            self.consume()
            self.consume("=>")
            return self.lambda_body(line, [])
        if self.cur == "id" and self.peek == ")" and self.peek_peek == "=>":
            ident = self.consume_id("func parameter name")
            self.consume()
            self.consume("=>")
            return self.lambda_body(line, [Param(ident)])
        if self.cur == "id" and self.peek in (",", ":"):
            params = self.params()
            self.consume("=>")
            return self.lambda_body(line, params)
        expr = self.expr()
        self.consume(")")
        return expr

    def params(self) -> list[Param]:
        acc = []
        if self.cur != ")":
            acc.append(self.param())
            while self.cur == ",":
                self.consume()
                acc.append(self.param())
        self.consume(")")
        return acc

    def param(self) -> Param:
        name = self.consume_id("func parameter name")
        if self.cur != ":":
            return Param(name)
        self.consume()
        return Param(name, self.expr())

    def lambda_body(self, line: int, params: list[Param]) -> Expr:
        body = self.expr()
        body = _optimize_last_return(body)
        return E("func", line, params=params, body=body)

    # -- token handling ----------------------------------------------------------
    def err(self, msg: str) -> AxonSyntaxError:
        return AxonSyntaxError(msg, self.start_line + self.cur_line)

    def ternary_err(self) -> AxonSyntaxError:
        return self.err("Ternary '?:' operator not supported (use if/else)")

    def cur_sym(self) -> str:
        return self.cur

    def cur_to_str(self) -> str:
        if self.cur == "id":
            return f"identifier '{self.cur_val}'"
        if self.cur == "val":
            return f"value {self.cur_val!r}"
        return self.cur

    def consume_id(self, expected: str) -> str:
        if self.cur != "id":
            raise self.err(f"Expected {expected}, not {self.cur_to_str()}")
        v = self.cur_val
        self.consume()
        return v

    def consume_id_or_keyword(self, expected: str) -> str:
        from baler.axon.tokenizer import KEYWORDS

        if self.cur in KEYWORDS:
            v = self.cur
            self.consume()
            return v
        return self.consume_id(expected)

    def consume_val(self):
        self.verify("val")
        v = self.cur_val
        self.consume()
        return v

    def verify(self, expected: str):
        if self.cur == expected:
            return
        if self.cur == "?":
            raise self.ternary_err()
        raise self.err(f"Expected {expected}, not {self.cur_to_str()}")

    def verify_eof(self):
        if self.cur == "eof":
            return
        if self.cur == "?":
            raise self.ternary_err()
        raise self.err(f"Expecting end of file, not {self.cur_to_str()}")

    def consume(self, expected: str | None = None):
        if expected is not None:
            self.verify(expected)
        self.nl = self.cur_line != self.peek_line
        self.cur, self.cur_val, self.cur_line = self.peek, self.peek_val, self.peek_line
        self.peek, self.peek_val, self.peek_line = self.peek_peek, self.peek_peek_val, self.peek_peek_line
        self.peek_peek = self.tz.next()
        self.peek_peek_val = self.tz.val
        self.peek_peek_line = self.tz.line


def _optimize_last_return(expr: Expr) -> Expr:
    if expr.type == "return":
        return expr.expr
    if expr.type == "block" and expr.exprs and expr.exprs[-1].type == "return":
        return E("block", expr.line, exprs=expr.exprs[:-1] + [_optimize_last_return(expr.exprs[-1])])
    return expr


def parse(src: str) -> Expr:
    return Parser(src).parse()


def parse_top(src: str) -> Expr:
    return Parser(src).parse_top()


def _is_top_name_type(e) -> bool:
    """Haxall's Expr.isTopNameType: a TopName whose simple name is a Typename."""
    if e is None or e.type != "topName":
        return False
    name = e.topName.rsplit("::", 1)[-1]
    return bool(name) and name[0].isupper()
