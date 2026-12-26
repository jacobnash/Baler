"""The Axon syntax tree, following Haxall 4.0.6's src/core/axon/fan/ast
(Block, Call, DefineVar, Expr, ExprType, Fn, Literal, Operators, TopFn,
TopName, Var .fan): node types, field names and the Expr.encode form.

    Copyright (c) 2009, SkyFoundry LLC (TopName.fan: Copyright (c) 2023)
    Licensed under the Academic Free License version 3.0
    (see HAXALL_LICENSE beside this file)

One node class, `Expr`, with a `type` naming the construct exactly as
Haxall's ExprType does, and the construct's fields (the same names Haxall's
Expr.walk uses, so `encode()` gives the dict Haxall's tests compare):

  literal     val                    a value (baler.axon.values / str / bool / None / date / time)
  var         name
  topName     topName                qualified "lib::name" or a Typename
  def         name, val              x: val   (define a local)
  assign      lhs, rhs               x = val
  and, or     lhs, rhs
  not, neg    operand
  eq ne lt le gt ge cmp add sub mul div   lhs, rhs
  if          cond, ifExpr, elseExpr (elseExpr omitted when absent: null)
  range       start, end             a..b
  list        vals
  dict        names, vals            {a, b: 1, -c} (marker / value / Remove)
  block       exprs                  do ... end
  call        func, args             f(x)
  dotCall     func, args             x.f(y): func is var "f", args[0] is x
  staticCall  func, args, funcName   Typename.f(...) - Fantom interop
  trapCall    func, args             x->tag: func var "trap", args [x, "tag"]
  partialCall func, args             f(_, 1): None marks a hole
  func        params, body           (a, b: 2) => body; params: [Param]
  return      expr
  throw       expr
  try         tryExpr, errVarName?, catchExpr

Every node has `line` (1-based, where it starts) for error messages.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from baler.axon.values import MARKER


@dataclass
class Param:
    name: str
    default: Expr | None = None

    def encode(self) -> dict:
        return {"name": self.name} if self.default is None else {"name": self.name, "def": self.default.encode()}


@dataclass
class Expr:
    type: str
    fields: dict = field(default_factory=dict)
    line: int = 0

    def __getattr__(self, name):
        try:
            return self.__dict__["fields"][name]
        except KeyError:
            raise AttributeError(name) from None

    # -- Haxall's encode form ------------------------------------------------
    def encode(self) -> dict:
        out = {"type": self.type}
        for k, v in self.fields.items():
            if k in ("funcName", "bareName") or (k in ("elseExpr", "errVarName") and v is None):
                continue
            if k == "elseExpr" and v.type == "literal" and v.val is None:
                continue  # Haxall: `if (c) x else null` is the same tree as `if (c) x`
            out[k] = _enc(v)
        return out

    @property
    def is_const(self) -> bool:
        if self.type == "literal":
            return True
        if self.type == "list":
            return all(v.is_const for v in self.vals)
        return False

    def const_val(self):
        if self.type == "literal":
            return self.val
        if self.type == "list":
            return [v.const_val() for v in self.vals]
        raise ValueError(f"not const: {self.type}")

    def __repr__(self):
        return f"Expr({self.type}, {self.fields!r})"


def _enc(v):
    if isinstance(v, (Expr, Param)):
        return v.encode()
    if isinstance(v, list):
        return [_enc(x) for x in v]
    return v


def E(type_: str, line: int = 0, **fields) -> Expr:
    return Expr(type_, fields, line)


NULL = E("literal", val=None)
TRUE = E("literal", val=True)
FALSE = E("literal", val=False)
MARKER_LIT = E("literal", val=MARKER)
