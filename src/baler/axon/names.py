"""Axon names in generated Python: one injective mangling shared by the
compiler (variables, functions) and baler.axon.lib (the `ax.` attributes).

An Axon name (a letter, then letters, digits and "_") keeps its text unless
it is a Python keyword, a name the generated code itself uses (ax, op, n, F,
None, True, False), or ends with "_"; those get one "_" appended.  The
mapping is injective: a mangled name always ends with "_", and a name that
already ends with "_" is always mangled, so two Axon names never meet.  The
compiler's own temporaries (_t1, _try2, _fn3) start with "_", which no Axon
name can, and pass through unchanged.
"""

from __future__ import annotations

import keyword
import re

RESERVED = frozenset({"ax", "op", "n", "F", "None", "True", "False"})

# Axon's identifier grammar for names that reach generated code unquoted
IDENT = re.compile(r"[A-Za-z][A-Za-z0-9_]*\Z")


def mangle(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"not an Axon identifier: {name!r}")
    if name.startswith("_"):
        return name
    if keyword.iskeyword(name) or keyword.issoftkeyword(name) or name in RESERVED or name.endswith("_"):
        return name + "_"
    return name
