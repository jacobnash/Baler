"""Compile Axon to readable Python that calls the baler.axon runtime.

    compile_expr(src)              -> module source defining `axon_expr()`
    compile_func(src, name)        -> module source defining `name(params)`

The generated code keeps Axon's names and argument order: Axon functions
are `ax.<name>(...)` (a trailing "_" when the name is a Python keyword),
operators and language constructs are `op.<name>(...)`, numbers are
`n(value, unit)`.  Statements become Python statements; an expression that
needs statements (an `if` with a block in it, a `try`, a `do`) is lifted
into statements before the expression that uses it, keeping Axon's
left-to-right evaluation order.

NEVER WRONG: whatever this compiler cannot translate with Axon's meaning -
an unknown function, Fantom interop, a variable defined twice in one
function - raises ConversionError naming the line and the construct, and
nothing is generated.
"""

from __future__ import annotations

import datetime as dt
import math

from baler.axon.names import IDENT, mangle
from baler.axon.parser import Parser
from baler.axon.syntax import Expr, Param
from baler.axon.tokenizer import AxonSyntaxError
from baler.axon.values import (
    MARKER,
    NA,
    REMOVE,
    DateSpan,
    Number,
    Ref,
    Symbol,
    Time,
    Uri,
)

HEADER = "from baler.axon.runtime import F, ax, n, op\n"

_BINOPS = {"add": "add", "sub": "sub", "mul": "mul", "div": "div", "eq": "eq", "ne": "ne", "lt": "lt",
           "le": "le", "gt": "gt", "ge": "ge", "cmp": "cmp"}


class ConversionError(Exception):
    """The Axon cannot be compiled with its meaning kept."""

    def __init__(self, msg: str, line: int | None = None, func: str | None = None):
        where = f"line {line}" if line else "?"
        if func:
            where += f", {func}"
        super().__init__(f"{where}: {msg}")
        self.msg, self.line, self.func = msg, line, func


# global functions a parameter default may call (see Compiler.default_ok)
DEFAULT_FUNCS = frozenset({"today", "yesterday", "now", "thisWeek", "thisMonth", "thisYear", "lastWeek",
                           "lastMonth", "lastYear", "pastWeek", "pastMonth", "pastYear", "standardPressure"})


def py_name(name: str) -> str:
    """The Python name of an Axon name (baler.axon.names.mangle: injective);
    anything that is not an identifier is refused, so no name can carry
    code into the generated module."""
    try:
        return mangle(name)
    except ValueError:
        raise ConversionError(f"name {name!r} is not an Axon identifier") from None


def check_func_name(name: str) -> str:
    if not isinstance(name, str) or not IDENT.match(name):
        raise ConversionError(f"function name {name!r} is not an Axon identifier (a letter, then letters, "
                              f"digits and _)")
    return name


# --- scopes ----------------------------------------------------------------------


class Scope:
    """One Axon call frame: a Python function."""

    def __init__(self, parent: Scope | None, params: list[str], fname: str):
        self.parent = parent
        self.locals: set[str] = set(params)
        self.params = set(params)
        self.fname = fname
        self.defined: set[str] = set(params)  # defined so far, in emission order
        # defined so far on every path (outside if branches, try/catch and the
        # right of and/or): reading these needs no check that they are bound
        self.sure: set[str] = set(params)
        self.cond = 0  # depth of conditional code being compiled
        # (root scope of compile_expr) getters for root variables that inner
        # functions fall back to: {name: getter name}
        self.getters: dict[str, str] = {}
        self.setters: dict[str, str] = {}
        self.nonlocals: set[str] = set()
        # what a `return` in the code being compiled meets first on its way
        # out (Haxall's ReturnErr): "try" - a try body, whose TryCatch makes
        # the value the try's (op.TryReturn); "op" - an operator's operand,
        # whose UnaryOp/BinaryOp.eval turns it into EvalErr("axon::ReturnErr")
        self.rctx: list[str] = []
        # set when an inner function reads or assigns this frame's variables:
        # (python name of the frame token, of the module-level op.Frames)
        self.frame: tuple[str, str] | None = None

    def owner(self, name: str) -> Scope | None:
        s = self
        while s is not None:
            if name in s.locals:
                return s
            s = s.parent
        return None


def _defs_in(e, acc: list, line_of: dict, paths: dict | None = None, path: tuple = (), catches: list | None = None):
    """Names defined (x: ...) or bound by catch in this function's own body
    (not inside nested lambdas).  `paths` collects, per name, the if/else
    branches each definition sits in: ((if node id, "then"|"else"), ...)."""
    if isinstance(e, Expr):
        if e.type == "func":
            return
        if e.type == "def":
            acc.append(e.name)
            line_of.setdefault(e.name, e.line)
            if paths is not None:
                paths.setdefault(e.name, []).append(path)
        if e.type == "try" and e.fields.get("errVarName"):
            acc.append(e.errVarName)
            if catches is not None:
                catches.append(e.errVarName)
            if paths is not None:
                paths.setdefault(e.errVarName, []).append(path)
        if e.type == "if":
            _defs_in(e.cond, acc, line_of, paths, path, catches)
            _defs_in(e.ifExpr, acc, line_of, paths, path + ((id(e), "then"),), catches)
            _defs_in(e.fields.get("elseExpr"), acc, line_of, paths, path + ((id(e), "else"),), catches)
            return
        for v in e.fields.values():
            _defs_in(v, acc, line_of, paths, path, catches)
    elif isinstance(e, list):
        for x in e:
            _defs_in(x, acc, line_of, paths, path, catches)


def _exclusive(a: tuple, b: tuple) -> bool:
    """Two definitions in opposite branches of one if: at most one runs."""
    sa = dict(a)
    return any(k in sa and sa[k] != side for k, side in b)


def _has_return(e) -> bool:
    if isinstance(e, Expr):
        if e.type == "func":
            return False
        if e.type == "return":
            return True
        return any(_has_return(v) for v in e.fields.values())
    if isinstance(e, list):
        return any(_has_return(x) for x in e)
    return False


# --- the compiler --------------------------------------------------------------------


class Out:
    def __init__(self):
        self.lines: list[str] = []

    def emit(self, indent: int, s: str):
        self.lines.append("    " * indent + s)


class Compiler:
    def __init__(self, known_funcs=None, self_name: str | None = None, siblings=frozenset()):
        from baler.axon.lib import FUNCS, LAZY

        self.funcs = FUNCS if known_funcs is None else known_funcs
        self.lazy = LAZY
        self.self_name = self_name
        # compile_expr: the outermost scope is Haxall's root frame, which every
        # function sees (CallFrame.isVisibleTo); for a function record the
        # root frame is its caller's, unknown here
        self.root_known = False
        # the other top-level functions of the library being compiled (and this one)
        self.siblings = set(siblings) | ({self_name} if self_name else set())
        self.used: set[str] = set()
        self.tmp = 0
        self.out: Out = Out()
        self.indent = 0
        self.scope: Scope | None = None
        # module-level lines the generated functions share (op.Frames stacks)
        self.prelude: list[str] = []

    # -- helpers ----------------------------------------------------------------
    def fresh(self, base="_t") -> str:
        self.tmp += 1
        return f"{base}{self.tmp}"

    def emit(self, s: str):
        self.out.emit(self.indent, s)

    def fail(self, msg: str, e: Expr | None = None, func: str | None = None):
        raise ConversionError(msg, e.line if isinstance(e, Expr) else None, func)

    # -- entry points --------------------------------------------------------------
    def function(self, name: str, params: list[Param], body: Expr, line: int) -> list[str]:
        out, indent = self.out, self.indent
        self.out, self.indent = Out(), 0
        sig = self.params_sig(params)
        parent = self.scope
        self.scope = Scope(parent, [p.name for p in params], name)
        defs, lines, paths, catches = [], {}, {}, []
        _defs_in(body, defs, lines, paths, catches=catches)
        seen = set()
        for d in [p.name for p in params] + defs:
            if d in DEFAULT_FUNCS:
                self.fail(f"a variable named '{d}' (a function a parameter default may call: Haxall evaluates "
                          f"defaults in the caller's frame, where this variable would shadow it)", None)
        for d in defs:
            if defs.count(d) == catches.count(d) and d not in self.scope.params:
                seen.add(d)
                continue  # only catch (e) binds it: TryCatch defines or assigns (AxonContext.defOrAssign)
            ps = paths.get(d, [])
            if d in seen and all(_exclusive(ps[i], ps[j]) for i in range(len(ps)) for j in range(i)) \
                    and d not in self.scope.params:
                continue  # defined in branches of an if that exclude each other: one runs at most
            if d in seen or d in self.scope.params:
                self.fail(f"variable '{d}' is defined twice in one function (Axon raises 'Symbol already "
                          f"bound' when the second definition runs; not reproduced)", None)
            seen.add(d)
        self.scope.locals |= set(defs)
        self.indent = 1
        body_out = Out()
        self.out = body_out
        self.param_defaults(params)
        self.stmt(body, "return")
        nl = sorted(self.scope.nonlocals)
        frame = self.scope.frame
        getters, setters = self.scope.getters, self.scope.setters
        self.scope = parent
        self.out, self.indent = out, indent
        lines_out = [f"def {py_name(name)}({sig}):"]
        if nl:
            lines_out.append("    nonlocal " + ", ".join(nl))
        body_lines = body_out.lines or ["    return None"]
        for n, g in sorted(getters.items()):
            body_lines = [f"    def {g}():", f"        return {py_name(n)}"] + body_lines
        for n, g in sorted(setters.items()):
            body_lines = [f"    def {g}(_v):", f"        nonlocal {py_name(n)}", f"        {py_name(n)} = _v"] + body_lines
        if frame:
            # Haxall finds a variable in the most recent live call frame of
            # the function that defines it; a closure that outlives that frame
            # sees no variable (see op.Frames)
            tok, stack = frame
            self.prelude.append(f"{stack} = op.Frames()")
            lines_out += [f"    {tok} = {stack}.enter()", "    try:"]
            lines_out += ["    " + ln for ln in body_lines]
            lines_out += ["    finally:", f"        {stack}.exit({tok})"]
        else:
            lines_out += body_lines
        return lines_out

    def captured(self, name: str, owner: Scope) -> str | None:
        """A check (an expression that is True or raises) that `owner`'s frame
        is still the live one, when this scope reads `name` from it across a
        function boundary; None when no check is needed."""
        if owner is self.scope:
            return None
        if owner.frame is None:
            tag = self.self_name or "expr"
            tok = self.fresh("_fr")
            owner.frame = (tok, f"_F{tok[3:]}_{tag}")
        tok, stack = owner.frame
        return f"{stack}.live({tok}, {name!r})"

    # -- variables that may be unbound -----------------------------------------
    #
    # Haxall (AxonContext.varFrame) reads a variable from the most recent
    # frame, on the call stack, of this function or a lexically enclosing one
    # - or the root frame, which every function sees - that has it at that
    # moment.  A Python name is bound per frame of its lexical owner; when
    # that frame has ended, or has not (yet) bound the name, the lookup goes
    # on: to the root frame's variable when that is the only other frame that
    # can have it, else it is refused.

    def root_scope(self) -> Scope:
        s = self.scope
        while s.parent is not None:
            s = s.parent
        return s

    def fallback(self, name: str, owner: Scope, assign: str | None = None) -> str:
        """An expression for `name` (or, with `assign`, that assigns it that
        value) when `owner`'s frame cannot give it: the root frame's variable,
        an Unknown symbol EvalErr, or Unsupported."""
        root = self.root_scope()
        func_too = name in self.funcs or name in self.siblings
        s = owner.parent
        while s is not None:
            if name in s.locals and not (self.root_known and s is root):
                return f"op.var_refused({name!r}, 'an enclosing function also has it')"
            s = s.parent
        if not self.root_known:
            return f"op.var_refused({name!r}, \"the caller's root frame may have it\")"
        if owner is not root and name in root.locals:
            root.getters[name] = f"_rg_{py_name(name)}"
            if assign is None:
                return f"op.root_var(_rg_{py_name(name)}, {name!r}, {func_too})"
            root.setters[name] = f"_rs_{py_name(name)}"
            return f"op.root_set(_rg_{py_name(name)}, _rs_{py_name(name)}, {name!r}, {assign})"
        if assign is not None:
            return f"op.unknown_var({name!r}, False)"  # Assign: Unknown symbol, never a function
        return f"op.unknown_var({name!r}, {func_too})"

    def guarded_read(self, name: str, owner: Scope) -> str:
        pn = py_name(name)
        tmp = self.fresh()
        check = self.captured(name, owner) if owner is not self.scope else None
        self.emit("try:")
        self.emit(f"    {tmp} = {pn} if {check} else op.NOVAR" if check else f"    {tmp} = {pn}")
        self.emit("except NameError:")
        self.emit(f"    {tmp} = op.NOVAR")
        self.emit(f"if {tmp} is op.NOVAR:")
        self.emit(f"    {tmp} = {self.fallback(name, owner)}")
        return tmp

    def params_sig(self, params: list[Param]) -> str:
        parts = []
        for p in params:
            if p.default is None:
                parts.append(py_name(p.name))
            elif self.is_scalar_const(p.default):
                parts.append(f"{py_name(p.name)}={self.literal_expr(p.default)}")
            else:
                if not self.default_ok(p.default):
                    self.fail(f"parameter '{p.name}' has a default that uses a variable "
                              f"(Haxall evaluates it in the caller's frame; not reproduced)", p.default)
                parts.append(f"{py_name(p.name)}=op.DEFAULT")
        return ", ".join(parts)

    def default_ok(self, e: Expr) -> bool:
        """A default Haxall evaluates the same in any frame: literals,
        collections and ranges of them, and calls of global functions on
        them.  (Haxall evaluates a default in the caller's frame, so a caller
        with a local variable named like a function called here would see a
        different value; Axon code does not do that in the corpus, and the
        compiler refuses to compile a local of that name.)"""
        t = e.type
        if t == "literal":
            return True
        if t == "neg":
            return self.default_ok(e.operand)
        if t in ("list", "dict"):
            return all(self.default_ok(v) for v in e.vals)
        if t == "range":
            return self.default_ok(e.start) and self.default_ok(e.end)
        if t in ("call", "dotCall") and e.func.type == "var":
            name = e.func.name
            if name not in DEFAULT_FUNCS or (name not in self.funcs and name not in self.siblings):
                return False
            return all(a is not None and self.default_ok(a) for a in e.args)
        return False

    def param_defaults(self, params: list[Param]):
        """Defaults that are not scalar constants: evaluated at each call
        (a fresh list/dict each time, as Haxall does), when the argument is
        missing (op.DEFAULT)."""
        for p in params:
            if p.default is None or self.is_scalar_const(p.default):
                continue
            scope, self.scope = self.scope, Scope(None, [], "<default>")
            before = len(self.out.lines)
            v = self.expr(p.default)
            self.scope = scope
            if len(self.out.lines) != before:
                self.fail(f"parameter '{p.name}' has a default that needs statements", p.default)
            self.emit(f"if {py_name(p.name)} is op.DEFAULT:")
            self.emit(f"    {py_name(p.name)} = {v}")

    def is_scalar_const(self, e: Expr) -> bool:
        return e.type == "literal" or e.type == "neg" and self.is_scalar_const(e.operand)

    def is_const(self, e: Expr) -> bool:
        if e.type == "literal":
            return True
        if e.type == "neg":
            return self.is_const(e.operand)
        if e.type == "list":
            return all(self.is_const(v) for v in e.vals)
        return False

    def literal_expr(self, e: Expr) -> str:
        if e.type == "literal":
            return lit(e.val, e)
        if e.type == "neg":
            return f"op.neg({self.literal_expr(e.operand)})"
        return "[" + ", ".join(self.literal_expr(v) for v in e.vals) + "]"

    # -- statements ------------------------------------------------------------------
    def stmt(self, e: Expr, mode):
        """Emit `e` as statements.  mode: "discard", "return", or ("set", var)."""
        t = e.type
        if t == "block":
            for x in e.exprs[:-1]:
                self.stmt(x, "discard")
            if e.exprs:
                self.stmt(e.exprs[-1], mode)
            else:
                self.finish("None", mode)
            return
        if t == "if":
            c = self.expr(e.cond)
            self.emit(f"if op.truth({c}):")
            self.scope.cond += 1
            self.body(e.ifExpr, mode)
            els = e.fields.get("elseExpr")
            if els is not None and not (els.type == "literal" and els.val is None):
                self.emit("else:")
                self.body(els, mode)
            elif mode != "discard":
                self.emit("else:")
                self.indent += 1
                self.finish("None", mode)
                self.indent -= 1
            self.scope.cond -= 1
            return
        if t == "return":
            v = self.expr(e.expr)
            top = self.scope.rctx[-1] if self.scope.rctx else None
            if top == "try":
                self.emit(f"raise op.TryReturn({v})")
            elif top == "op":
                self.emit(f"raise op.return_in_operand({v})")
            else:
                self.emit(f"return {v}")
            return
        if t == "throw":
            v = self.expr(e.expr)
            self.emit(f"raise op.throw({v})")
            return
        if t == "try":
            self.try_stmt(e, mode)
            return
        if t == "def":
            self.define(e)
            if mode != "discard":
                self.finish(py_name(e.name), mode)
            return
        if t == "assign":
            name = self.assign(e)
            if mode != "discard":
                self.finish(name, mode)
            return
        if t == "func" and mode == "discard":
            return  # a lambda nobody keeps
        self.finish(self.expr(e), mode)

    def finish(self, v: str, mode):
        if mode == "return":
            self.emit(f"return {v}")
        elif mode != "discard":
            self.emit(f"{mode[1]} = {v}")
        elif not _pure(v):
            self.emit(v)  # a call kept for its effects

    def body(self, e: Expr, mode):
        """`e` as the indented body of an if/else/try/except: never empty."""
        self.indent += 1
        before = len(self.out.lines)
        self.stmt(e, mode)
        if len(self.out.lines) == before:
            self.emit("pass")
        self.indent -= 1

    def define(self, e: Expr):
        name = e.name
        if e.val.type == "func":
            self.lambda_def(py_name(name), e.val)
        else:
            v = self.expr(e.val)
            self.emit(f"{py_name(name)} = {v}")
        self.scope.defined.add(name)
        if self.scope.cond == 0:
            self.scope.sure.add(name)

    def assign(self, e: Expr) -> str:
        if e.lhs.type != "var":
            self.fail("assignment to something other than a variable (Fantom interop)", e)
        name = e.lhs.name
        owner = self.scope.owner(name)
        if owner is None:
            self.fail(f"assignment to unknown variable '{name}' (Axon raises 'Unknown symbol')", e)
        (v,) = self.operands([e.rhs])
        pn = py_name(name)
        if owner is self.scope and name in self.scope.sure:
            self.emit(f"{pn} = {v}")
            return pn
        # Haxall assigns the variable in the most recent visible frame that has it
        tmp, ok = self.fresh(), self.fresh()
        self.emit(f"{tmp} = {v}")
        if owner is not self.scope:
            self.declare_nonlocal(name, owner)
            self.emit(f"{ok} = {self.captured(name, owner)}")
        else:
            self.emit(f"{ok} = True")
        self.emit(f"if {ok}:")
        self.emit("    try:")
        self.emit(f"        {pn}")
        self.emit("    except NameError:")
        self.emit(f"        {ok} = False")
        self.emit(f"if {ok}:")
        self.emit(f"    {pn} = {tmp}")
        self.emit("else:")
        self.emit(f"    {self.fallback(name, owner, tmp)}")
        return tmp

    def declare_nonlocal(self, name: str, owner: Scope):
        s = self.scope
        while s is not owner:
            s.nonlocals.add(py_name(name))
            s = s.parent

    def try_stmt(self, e: Expr, mode):
        # Haxall's TryCatch catches the ReturnErr a `return` raises: a return
        # inside the try body ends the try expression with that value, not the
        # function.  Such a return raises op.TryReturn, caught here.
        target = mode
        res = None
        if mode == "return":
            res = self.fresh()
            target = ("set", res)
        returns = _has_return(e.tryExpr)
        self.emit("try:")
        self.scope.cond += 1
        self.scope.rctx.append("try")
        self.body(e.tryExpr, target)
        self.scope.rctx.pop()
        if returns:
            self.emit("except op.TryReturn as _ret:")
            self.indent += 1
            if target == "discard":
                self.emit("pass")
            else:
                self.emit(f"{target[1]} = _ret.val")
            self.indent -= 1
        self.emit("except op.AxonErr as _err:")
        self.indent += 1
        var = e.fields.get("errVarName")
        if var:
            self.emit(f"{py_name(var)} = op.caught(_err)")
            self.scope.defined.add(var)
        self.indent -= 1
        self.body(e.catchExpr, target)
        self.scope.cond -= 1
        if res is not None:
            self.emit(f"return {res}")

    # -- expressions -----------------------------------------------------------------
    def expr(self, e: Expr) -> str:
        t = e.type
        m = getattr(self, "x_" + t, None)
        if m is None:
            if t in _BINOPS:
                a, b = self.operands([e.lhs, e.rhs])
                return f"op.{_BINOPS[t]}({a}, {b})"
            self.fail(f"unsupported construct '{t}'", e)
        return m(e)

    def exprs(self, es: list) -> list[str]:
        """Compile in order; spill earlier results to temporaries when a later
        one needs statements, so evaluation order is Axon's."""
        out = []
        for x in es:
            if x is None:
                out.append(None)
                continue
            mark = len(self.out.lines)
            saved = self.out.lines
            self.out.lines = []
            v = self.expr(x)
            new = self.out.lines
            self.out.lines = saved
            if new:
                for i, prev in enumerate(out):
                    if prev is not None and not _pure(prev):
                        tmp = self.fresh()
                        self.emit(f"{tmp} = {prev}")
                        out[i] = tmp
                self.out.lines.extend(new)
            del mark
            out.append(v)
        return out

    def via_stmt(self, e: Expr) -> str:
        tmp = self.fresh()
        self.stmt(e, ("set", tmp))
        return tmp

    def x_literal(self, e):
        return lit(e.val, e)

    def x_var(self, e):
        name = e.name
        owner = self.scope.owner(name)
        if owner is not None:
            if owner is self.scope and name not in self.scope.defined and (name in self.funcs
                                                                          or name in self.siblings):
                self.fail(f"'{name}' is used before this function defines a variable of that name, and is also "
                          f"a function (Axon calls the function until the variable exists; not reproduced)", e)
            if owner is self.scope and name in self.scope.sure:
                return py_name(name)
            return self.guarded_read(name, owner)
        if name in self.siblings:
            return self.sibling(name, e)
        if name in self.funcs:
            return f"ax.{py_name(name)}"
        self.refused(name, e)
        self.fail(f"unknown name '{name}'", e, name)

    def sibling(self, name, e) -> str:
        if name in self.funcs or name in self.lazy:
            self.fail(f"'{name}' is both a function of this library and a core function (which one Haxall "
                      f"calls is not reproduced)", e, name)
        self.used.add(name)
        return py_name(name)

    def x_topName(self, e):
        q = e.topName
        _lib, _, name = q.rpartition("::")
        if name[:1].isupper():
            self.fail(f"Fantom type or spec '{q}' (interop not supported)", e)
        if name in self.funcs:
            return f"ax.{py_name(name)}"
        self.refused(name, e)
        self.fail(f"unknown function '{q}'", e, q)

    def refused(self, name, e):
        from baler.axon.lib import REFUSED
        if name in REFUSED and name not in self.siblings:
            self.fail(f"'{name}' is not supported: {REFUSED[name]}", e, name)

    def operands(self, es) -> list:
        """An operator's operands (see Scope.rctx)."""
        scope = self.scope
        scope.rctx.append("op")
        try:
            return self.exprs(es)
        finally:
            scope.rctx.pop()

    def x_neg(self, e):
        (a,) = self.operands([e.operand])
        return f"op.neg({a})"

    def x_not(self, e):
        (a,) = self.operands([e.operand])
        return f"op.not_({a})"

    def x_and(self, e):
        return self.short_circuit(e, "and")

    def x_or(self, e):
        return self.short_circuit(e, "or")

    def short_circuit(self, e, word):
        (a,) = self.operands([e.lhs])
        saved = self.out.lines
        self.out.lines = []
        self.scope.cond += 1
        (b,) = self.operands([e.rhs])
        self.scope.cond -= 1
        new = self.out.lines
        self.out.lines = saved
        if not new:
            return f"(op.cond({a}) {word} op.cond({b}))"
        tmp = self.fresh()
        self.emit(f"{tmp} = op.cond({a})")
        self.emit(f"if {'' if word == 'and' else 'not '}{tmp}:")
        self.indent += 1
        self.out.lines.extend("    " * 1 + ln for ln in new)  # lines were emitted at this indent - 1
        self.emit(f"{tmp} = op.cond({b})")
        self.indent -= 1
        return tmp

    def x_if(self, e):
        c = self.expr(e.cond)
        scope = self.scope
        scope.cond += 1
        try:
            return self._x_if(e, c)
        finally:
            scope.cond -= 1

    def _x_if(self, e, c):
        parts = []
        for br in (e.ifExpr, e.fields.get("elseExpr")):
            if br is None:
                parts.append(("None", []))
                continue
            saved = self.out.lines
            self.out.lines = []
            v = self.expr(br) if br.type not in ("block", "return", "throw", "try", "def", "assign", "if") \
                else None
            new = self.out.lines
            self.out.lines = saved
            parts.append((v, new))
        if all(v is not None and not new for v, new in parts):
            return f"({parts[0][0]} if op.truth({c}) else {parts[1][0]})"
        tmp = self.fresh()
        self.emit(f"if op.truth({c}):")
        self.indent += 1
        self.stmt(e.ifExpr, ("set", tmp))
        self.indent -= 1
        self.emit("else:")
        self.indent += 1
        els = e.fields.get("elseExpr")
        if els is None:
            self.emit(f"{tmp} = None")
        else:
            self.stmt(els, ("set", tmp))
        self.indent -= 1
        return tmp

    def x_block(self, e):
        return self.via_stmt(e)

    def x_try(self, e):
        return self.via_stmt(e)

    def x_return(self, e):
        self.stmt(e, "return")
        return "None"

    def x_throw(self, e):
        self.stmt(e, "discard")
        return "None"

    def x_def(self, e):
        self.define(e)
        return py_name(e.name)

    def x_assign(self, e):
        return self.assign(e)

    def x_list(self, e):
        return "[" + ", ".join(self.exprs(e.vals)) + "]"

    def x_dict(self, e):
        vals = self.exprs(e.vals)
        items = ", ".join(f"{name!r}: {v}" for name, v in zip(e.names, vals))
        return f"op.dict_({{{items}}})"

    def x_range(self, e):
        a, b = self.exprs([e.start, e.end])
        return f"op.range_({a}, {b})"

    def x_func(self, e):
        name = self.fresh("_fn")
        return self.lambda_def(name, e)

    def lambda_def(self, name: str, e: Expr) -> str:
        """A lambda: a Python lambda when its body is one expression, else a def."""
        body = e.body
        simple_params = all((p.default is None or self.is_scalar_const(p.default)) and p.name not in DEFAULT_FUNCS
                            for p in e.params)
        if simple_params and body.type not in ("block", "if", "try", "return", "throw", "def", "assign") \
                and not _has_return(body):
            # try it as one expression in a scope of its own
            out, indent = self.out, self.indent
            self.out = Out()
            parent = self.scope
            self.scope = Scope(parent, [p.name for p in e.params], name)
            try:
                v = self.expr(body)
                # a frame an inner function checks needs the def form (Compiler.function)
                ok = not self.out.lines and not self.scope.nonlocals and self.scope.frame is None
            finally:
                self.scope = parent
                self.out, self.indent = out, indent
            if ok:
                sig = self.params_sig(e.params)
                expr = f"op.func(lambda {sig}: {v})" if sig else f"op.func(lambda: {v})"
                if name.startswith("_fn"):
                    return expr
                self.emit(f"{name} = {expr}")
                return name
        lines = self.function(name, e.params, body, e.line)
        self.emit("@op.func")
        for ln in lines:
            self.emit(ln)
        return name

    def x_call(self, e):
        f = e.func
        if f.type == "var":
            return self.call_named(f.name, e.args, e, f)
        if f.type == "topName":
            q = f.topName
            name = q.rpartition("::")[2]
            if name[:1].isupper():
                self.fail(f"Fantom interop '{q}' is not supported", e)
            return self.call_named(name, e.args, e, f, qualified=True)
        fv, *args = self.exprs([f] + list(e.args))
        return f"op.call({', '.join([fv] + args)})"

    def x_dotCall(self, e):
        return self.call_named(e.func.name, e.args, e, e.func)

    def call_named(self, name, args, e, fexpr, qualified=False):
        if not qualified and self.scope.owner(name) is not None:
            # the variable is read before the arguments run (they may assign it)
            fv, *vals = self.exprs([fexpr] + list(args))
            return f"op.call({', '.join([fv] + vals)})"
        if name in self.siblings and not qualified:
            fn = self.sibling(name, e)
            vals = self.exprs(list(args))
            return f"{fn}({', '.join(vals)})"
        if name in self.lazy:
            return self.lazy[name](self, args, e)
        if name not in self.funcs:
            self.refused(name, e)
            self.fail(f"function '{name}' is not supported", e, name)
        vals = self.exprs(list(args))
        return f"ax.{py_name(name)}({', '.join(vals)})"

    def x_partialCall(self, e):
        f = e.func
        if f.type != "var":
            self.fail("partial call of an expression", e)
        fv, *vals = self.exprs([f] + list(e.args))
        return f"op.partial({fv}, [{', '.join('None' if v is None else v for v in vals)}])"

    def x_trapCall(self, e):
        target, name = e.args
        (t,) = self.exprs([target])
        if "trap" in self.funcs:
            return f"ax.trap({t}, {name.val!r})"
        return f"op.trap({t}, {name.val!r})"

    def x_staticCall(self, e):
        self.fail(f"Fantom interop '{e.func.topName}' is not supported", e)


def _pure(v: str) -> bool:
    """A Python expression with no effects and nothing a later statement could
    change: a literal."""
    if v in ("None", "True", "False"):
        return True
    if v.startswith(("n(", "op.date(", "op.time(", "op.MARKER", "op.REMOVE", "op.NA")) and v.count("(") <= 1:
        return True
    return v[:1] in "\"'" and v.endswith(v[0]) and "\n" not in v


def lit(v, e=None) -> str:
    if v is None:
        return "None"
    if v is True:
        return "True"
    if v is False:
        return "False"
    if isinstance(v, str):
        return repr(v)
    if isinstance(v, Number):
        f = v.val
        if math.isnan(f) or math.isinf(f):
            # through op: a variable named `float` must not change the literal
            return f"op.special({str(f)!r}{', ' + repr(v.unit) if v.unit else ''})"
        num = str(int(f)) if f == int(f) and abs(f) < 1e15 else repr(f)
        return f"n({num}, {v.unit!r})" if v.unit else f"n({num})"
    if isinstance(v, Time):
        args = [v.hour, v.minute] + ([v.second] if v.second or v.nanos else []) + ([v.nanos] if v.nanos else [])
        return f"op.time({', '.join(map(str, args))})"
    if isinstance(v, dt.date):
        return f"op.date({v.year}, {v.month}, {v.day})"
    if isinstance(v, Ref):
        return f"op.ref({v.id!r})"
    if isinstance(v, Uri):
        return f"op.uri({v.val!r})"
    if isinstance(v, Symbol):
        return f"op.symbol({v.name!r})"
    if isinstance(v, DateSpan) and v.kind == "month":
        return f"op.month({v.start.year}, {v.start.month})"
    if v is MARKER:
        return "op.MARKER"
    if v is REMOVE:
        return "op.REMOVE"
    if v is NA:
        return "op.NA"
    raise ConversionError(f"literal {v!r}", e.line if e is not None else None)


# --- public -------------------------------------------------------------------------


def _parse(src: str, top: bool):
    try:
        p = Parser(src)
        return p.parse_top() if top else p.parse()
    except AxonSyntaxError as err:
        raise ConversionError(f"syntax error: {err.msg_text}", err.line_no) from err


def compile_expr(src: str, name: str = "axon_expr") -> str:
    """Python source for an Axon expression, as a function of no arguments."""
    check_func_name(name)
    tree = _parse(src, False)
    c = Compiler()
    c.root_known = True
    body = c.function(name, [], tree, 1)
    return HEADER + "\n\n" + "\n".join(c.prelude + c.out.lines + body) + "\n"


def compile_func(src: str, name: str) -> str:
    """Python source for an Axon function record's src: `(params) => body`."""
    lines, _ = _compile_def(src, name, frozenset())
    return HEADER + "\n\n" + "\n".join(lines) + "\n"


def _compile_def(src: str, name: str, siblings) -> tuple[list[str], set[str]]:
    check_func_name(name)
    tree = _parse(src, True)
    if tree.type != "func":
        raise ConversionError("not a function", tree.line)
    c = Compiler(self_name=name, siblings=siblings)
    body = c.function(name, tree.params, tree.body, tree.line)
    return c.prelude + c.out.lines + ["@op.func"] + body, c.used - {name}


def compile_lib(funcs: dict[str, str]) -> dict[str, str | ConversionError]:
    """A library of top-level functions ({name: src}) that call each other:
    for each function, a module defining it and every function it calls,
    or the ConversionError that stops it (its own, or that of a function it
    calls)."""
    done: dict[str, tuple] = {}
    # a name that is not an identifier never reaches generated code, not even as a sibling
    bad = {k: ConversionError(f"function name {k!r} is not an Axon identifier", None) for k in funcs
           if not isinstance(k, str) or not IDENT.match(k)}
    funcs = {k: v for k, v in funcs.items() if k not in bad}
    for name, src in funcs.items():
        try:
            done[name] = _compile_def(src, name, frozenset(funcs))
        except ConversionError as e:
            done[name] = e
        except RecursionError:
            done[name] = ConversionError("too deeply nested", None, name)
    out: dict[str, str | ConversionError] = {}
    for name in funcs:
        seen, todo, err = [], [name], None
        while todo and err is None:
            f = todo.pop()
            if f in seen:
                continue
            seen.append(f)
            r = done[f]
            if isinstance(r, ConversionError):
                err = r if f == name else ConversionError(f"calls '{f}', which cannot be converted: {r}",
                                                          None, f)
            else:
                todo.extend(sorted(r[1]))
        out[name] = err if err is not None else HEADER + "\n\n" + "\n\n".join(
            "\n".join(done[f][0]) for f in seen) + "\n"
    out.update(bad)
    return out
