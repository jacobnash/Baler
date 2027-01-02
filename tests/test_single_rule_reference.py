"""The reference says what the code does (#571): every function a rule's code can use is described with an example,
help() answers for it, and every default the reference states is the function's own."""

from __future__ import annotations

import ast
import inspect

import pytest

from baler.single import alarms, code_places, console_ref, runner


def _real_signatures() -> dict[str, tuple[dict, bool]]:
    """{name: ({parameter: default or inspect.Parameter.empty}, takes **kwargs)} of the functions the reference
    names: the console's from the worker's API object, a rule's from the source of the helpers a rule runs."""
    out: dict[str, tuple[dict, bool]] = {}
    for e in console_ref.REFERENCE:
        f = getattr(runner._Api, e["name"], None)
        if inspect.isfunction(f):
            sig = inspect.signature(f)
            out[e["name"]] = ({k: p.default for k, p in list(sig.parameters.items())[1:]},
                              any(p.kind is p.VAR_KEYWORD for p in sig.parameters.values()))
    for node in ast.parse(alarms.FRAME_HELPERS).body:
        if isinstance(node, ast.FunctionDef):
            a = node.args
            names = [x.arg for x in a.args]
            defaults = [inspect.Parameter.empty] * (len(names) - len(a.defaults)) + [ast.literal_eval(d) for d in a.defaults]
            out.setdefault(node.name, (dict(zip(names, defaults)), a.kwarg is not None))
    return out


def test_every_function_a_rule_can_use_has_a_description_and_an_example():
    helpers = code_places._frame_helpers()
    assert {"sib", "running", "occupied", "held"} <= set(helpers) | {"held"} and len(helpers) > 10
    bad = []
    for name in sorted({*helpers, "held"}):
        e = console_ref.BY_NAME.get(name)
        code = (e or {}).get("rule_example") or ((e or {}).get("rule") and e["example"])  # example in rule code
        if not (e and e["summary"].strip() and code and e["call"].startswith(name + "(")):
            bad.append(name)
    assert not bad, f"no description and example for: {bad}"


def test_help_answers_for_each_rule_function_by_name():
    api = runner._Api("UTC")
    for name in sorted({*code_places._frame_helpers(), "held"}):
        got = api.help(name)
        assert name + "(" in got and "Example" in got, (name, got)
    assert "run status" in api.help("running") and "rule" in api.help("sib")
    assert "help()" in api.help("nope")  # an unknown name still says where to look


def test_the_console_still_has_exactly_its_own_names():
    assert not {e["name"] for e in console_ref.RULE_REFERENCE} & set(console_ref.NAMES)


def test_every_default_the_reference_states_is_the_functions_own():
    real = _real_signatures()
    wrong = []
    for e in [*console_ref.REFERENCE, *console_ref.RULE_REFERENCE]:
        if e["name"] not in real:  # pd, np, fn: not functions with a signature
            continue
        params, kwargs = real[e["name"]]
        call = ast.parse(e["call"], mode="eval").body
        assert isinstance(call, ast.Call), e["name"]
        stated = []  # the defaults it states (name=value); a positional name is the page's word for it, not checked
        for k in call.keywords:
            try:
                stated.append((k.arg, ast.literal_eval(k.value)))
            except ValueError:
                stated.append((k.arg, inspect.Parameter.empty))
        for name, default in stated:
            if default is Ellipsis or default == {Ellipsis}:  # `...` or {...}: a shape, not a default
                continue
            if name not in params:
                if not kwargs:
                    wrong.append((e["name"], name, "not a parameter"))
            elif default is not inspect.Parameter.empty and params[name] != default:
                wrong.append((e["name"], name, f"reference {default!r}, function {params[name]!r}"))
    assert not wrong, wrong


def test_the_default_check_catches_a_drifted_default(monkeypatch):
    drifted = [{**e, "call": "degree_days(temps, base=18.0, kind='heating')"} if e["name"] == "degree_days" else e
               for e in console_ref.REFERENCE]
    monkeypatch.setattr(console_ref, "REFERENCE", drifted)
    with pytest.raises(AssertionError, match="base"):
        test_every_default_the_reference_states_is_the_functions_own()
