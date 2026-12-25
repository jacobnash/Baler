"""baler.axon: Axon, the SkySpark/Haxall scripting language, compiled to Python.

Stage 1 (this module set): a complete Axon parser to a syntax tree.
  - tokenizer.py / parser.py: ported from Haxall 4.0.6's open-source
    Tokenizer.fan and Parser.fan (Copyright (c) 2009, SkyFoundry LLC,
    Academic Free License 3.0 - see HAXALL_LICENSE beside this file).
  - syntax.py: the tree, with `encode()` producing the same dict form as
    Haxall's Expr.encode, so Haxall's own parser tests check it.
  - values.py: the literal value types the tokenizer produces.

Generation into a runtime library and the runtime itself come in later
stages.
"""

from baler.axon.parser import Parser, parse  # noqa: F401
from baler.axon.tokenizer import AxonSyntaxError  # noqa: F401
