"""
Mutation benchmark: one controlled edit applied to a real Ada package
spec, with the label the edit implies by construction (roadmap Step 4,
layer 3b). Edits are located with Libadalang and stay syntactically
valid (checked with GNAT by the caller when a compiler is available).

Each operator takes the spec text and a parsed package declaration and
returns a Mutation or None when the spec offers no suitable target.
"""
import random
from dataclasses import dataclass
from typing import Callable

import libadalang as lal

from lasv.detector import root_tagged_types

# Names introduced by mutations; unlikely to clash with real code
ADDED_OP = "Lasv_Added_Operation"
ADDED_PARAM = "Lasv_Option"
HIDDEN_OBJ = "Lasv_Hidden"
FORMAL = "Lasv_Size"

# Predefined parameter types and an unrelated replacement for each
TYPE_SWAP = {"integer": "Float", "natural": "Float", "positive": "Float",
             "float": "Integer", "boolean": "Character",
             "string": "Wide_String", "character": "Wide_Character"}
INTEGERS = {"integer", "natural"}


@dataclass
class Mutation:
    """A mutated spec and its label."""
    operator: str
    new_text: str
    severity: str       # "MAJOR", "minor" or "none"
    category: str       # a lasv.prompts.CATEGORIES value, or "none"
    entity: str
    description: str


class _Text:
    """Spec text with line/column to offset conversion."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.starts = [0]
        for i, c in enumerate(text):
            if c == "\n":
                self.starts.append(i + 1)

    def offset(self, line: int, col: int) -> int:
        """Offset of a 1-based line and column."""
        return self.starts[line - 1] + col - 1

    def span(self, node: object) -> tuple[int, int]:
        """Start and end offsets of a node (end exclusive)."""
        r = node.sloc_range
        return (self.offset(r.start.line, r.start.column),
                self.offset(r.end.line, r.end.column))

    def replace(self, start: int, end: int, new: str) -> str:
        """The text with [start, end) replaced."""
        return self.text[:start] + new + self.text[end:]


def parse_package(text: str) -> object | None:
    """The package declaration of a spec (generic or not), or None."""
    unit = lal.AnalysisContext().get_from_buffer(
        "spec.ads", text.encode("utf-8"))
    if unit.diagnostics or unit.root is None:
        return None
    item = getattr(unit.root.f_body, "f_item", None)
    if item is None:
        return None
    if type(item).__name__ in ("PackageDecl", "GenericPackageDecl"):
        return item
    return None


def _public(item: object) -> object:
    """Public part of a (generic) package declaration."""
    pkg = item.f_package_decl if type(item).__name__ == \
        "GenericPackageDecl" else item
    return pkg.f_public_part


def _private_part(item: object) -> object | None:
    pkg = item.f_package_decl if type(item).__name__ == \
        "GenericPackageDecl" else item
    return pkg.f_private_part


def _subprograms(item: object) -> list:
    """Top-level visible subprogram declarations."""
    return [d for d in _public(item).f_decls
            if type(d).__name__ == "SubpDecl"]


def _name(subp: object) -> str:
    return subp.f_subp_spec.f_subp_name.text


def _params(subp: object) -> list:
    params = subp.f_subp_spec.f_subp_params
    return list(params.f_params) if params is not None else []


def _plain_type(param: object) -> str:
    """Lower-cased type mark of a parameter, '' if not a simple name."""
    text = param.f_type_expr.text.strip()
    return text.lower() if text.replace("_", "").replace(".", "") \
        .isalnum() else ""


def _indent(text: _Text, node: object) -> str:
    line = node.sloc_range.start.line
    start = text.starts[line - 1]
    body = text.text[start:]
    return body[:len(body) - len(body.lstrip(" "))]


Operator = Callable[[_Text, object, random.Random], Mutation | None]


def remove_subprogram(t: _Text, item: object,
                      rng: random.Random) -> Mutation | None:
    """Delete a visible subprogram declaration: MAJOR."""
    subps = _subprograms(item)
    if not subps:
        return None
    s = rng.choice(subps)
    start, end = t.span(s)
    return Mutation("remove_subprogram", t.replace(start, end, ""),
                    "MAJOR", "declaration_removed", _name(s),
                    f"Subprogram {_name(s)} removed")


def add_subprogram(t: _Text, item: object,
                   _rng: random.Random) -> Mutation | None:
    """Add a visible procedure: minor."""
    decls = list(_public(item).f_decls)
    if not decls:
        return None
    last = decls[-1]
    _, end = t.span(last)
    new = f"\n{_indent(t, last)}procedure {ADDED_OP};"
    return Mutation("add_subprogram", t.replace(end, end, new), "minor",
                    "declaration_added", ADDED_OP,
                    f"Procedure {ADDED_OP} added")


def _with_params(item: object, pred: Callable) -> list:
    return [(s, p) for s in _subprograms(item) for p in _params(s)
            if pred(p)]


def mode_in_to_in_out(t: _Text, item: object,
                      rng: random.Random) -> Mutation | None:
    """Change an 'in' parameter of a procedure to 'in out': MAJOR."""
    cands = _with_params(item, lambda p: (
        (p.f_mode is None or p.f_mode.text.strip().lower() in ("", "in"))
        and _plain_type(p) and p.f_default_expr is None))
    cands = [(s, p) for s, p in cands
             if s.f_subp_spec.f_subp_returns is None]
    if not cands:
        return None
    s, p = rng.choice(cands)
    start, end = t.span(p.f_type_expr)
    mode_start = start
    if p.f_mode is not None and p.f_mode.text.strip():
        mode_start, _ = t.span(p.f_mode)
    new = t.replace(mode_start, end, "in out " + p.f_type_expr.text)
    return Mutation("mode_in_to_in_out", new, "MAJOR", "parameter_mode",
                    _name(s), f"Parameter of {_name(s)} now in out")


def _append_param(t: _Text, s: object, decl: str) -> str:
    params = s.f_subp_spec.f_subp_params
    if params is not None:
        _, end = t.span(params)
        return t.replace(end - 1, end - 1, f"; {decl}")
    _, end = t.span(s.f_subp_spec.f_subp_name)
    return t.replace(end, end, f" ({decl})")


def add_defaulted_param(t: _Text, item: object,
                        rng: random.Random) -> Mutation | None:
    """Append a parameter with a default: minor (codebook C3)."""
    subps = _subprograms(item)
    if not subps:
        return None
    s = rng.choice(subps)
    new = _append_param(t, s, f"{ADDED_PARAM} : Boolean := False")
    return Mutation("add_defaulted_param", new, "minor",
                    "defaulted_parameter", _name(s),
                    f"Defaulted parameter added to {_name(s)}")


def add_required_param(t: _Text, item: object,
                       rng: random.Random) -> Mutation | None:
    """Append a parameter without default: MAJOR."""
    subps = _subprograms(item)
    if not subps:
        return None
    s = rng.choice(subps)
    new = _append_param(t, s, f"{ADDED_PARAM} : Boolean")
    return Mutation("add_required_param", new, "MAJOR", "parameter_type",
                    _name(s), f"Required parameter added to {_name(s)}")


def change_param_type(t: _Text, item: object,
                      rng: random.Random) -> Mutation | None:
    """Give a parameter an unrelated predefined type: MAJOR."""
    cands = _with_params(item, lambda p: _plain_type(p) in TYPE_SWAP
                         and p.f_default_expr is None)
    if not cands:
        return None
    s, p = rng.choice(cands)
    start, end = t.span(p.f_type_expr)
    new = t.replace(start, end, TYPE_SWAP[_plain_type(p)])
    return Mutation("change_param_type", new, "MAJOR", "parameter_type",
                    _name(s), f"Parameter type of {_name(s)} changed")


def narrow_subtype(t: _Text, item: object,
                   rng: random.Random) -> Mutation | None:
    """Narrow an Integer/Natural 'in' parameter to Positive: MAJOR."""
    cands = _with_params(item, lambda p: _plain_type(p) in INTEGERS
                         and (p.f_mode is None
                              or p.f_mode.text.strip().lower()
                              in ("", "in"))
                         and p.f_default_expr is None)
    if not cands:
        return None
    s, p = rng.choice(cands)
    start, end = t.span(p.f_type_expr)
    new = t.replace(start, end, "Positive")
    return Mutation("narrow_subtype", new, "MAJOR", "subtype_range",
                    _name(s), f"Parameter of {_name(s)} narrowed")


def _no_aspects(s: object) -> bool:
    return s.f_aspects is None


def add_pre(t: _Text, item: object,
            rng: random.Random) -> Mutation | None:
    """Add a precondition on an integer parameter: MAJOR."""
    cands = [(s, p) for s, p in _with_params(
        item, lambda p: _plain_type(p) in INTEGERS | {"positive"})
        if _no_aspects(s)]
    if not cands:
        return None
    s, p = rng.choice(cands)
    _, end = t.span(s)
    name = p.f_ids[0].text
    new = t.replace(end - 1, end - 1, f"\n  with Pre => {name} > 1")
    return Mutation("add_pre", new, "MAJOR", "contract_aspect", _name(s),
                    f"Precondition added to {_name(s)}")


def add_post(t: _Text, item: object,
             rng: random.Random) -> Mutation | None:
    """Add a postcondition to an integer function: minor."""
    cands = [s for s in _subprograms(item)
             if s.f_subp_spec.f_subp_returns is not None
             and s.f_subp_spec.f_subp_returns.text.strip().lower()
             in INTEGERS | {"positive"} and _no_aspects(s)
             and "." not in _name(s) and not _name(s).startswith('"')]
    if not cands:
        return None
    s = rng.choice(cands)
    _, end = t.span(s)
    new = t.replace(end - 1, end - 1,
                    f"\n  with Post => {_name(s)}'Result >= 0")
    return Mutation("add_post", new, "minor", "contract_aspect", _name(s),
                    f"Postcondition added to {_name(s)}")


def mark_obsolescent(t: _Text, item: object,
                     rng: random.Random) -> Mutation | None:
    """Mark a subprogram obsolescent: minor (deprecation)."""
    subps = [s for s in _subprograms(item)
             if not _name(s).startswith('"')]
    if not subps:
        return None
    s = rng.choice(subps)
    _, end = t.span(s)
    new = t.replace(end, end, f"\n{_indent(t, s)}pragma Obsolescent "
                    f"({_name(s)});")
    return Mutation("mark_obsolescent", new, "minor", "deprecation",
                    _name(s), f"{_name(s)} marked obsolescent")


def private_part_only(t: _Text, item: object,
                      _rng: random.Random) -> Mutation | None:
    """Add an object to the private part: no API change."""
    priv = _private_part(item)
    if priv is None:
        return None
    start, _ = t.span(priv)
    new = t.replace(start, start,
                    f"\n   {HIDDEN_OBJ} : Integer := 0;")
    return Mutation("private_part_only", new, "none", "none", HIDDEN_OBJ,
                    "Object added to the private part")


def generic_formal_required(t: _Text, item: object,
                            _rng: random.Random) -> Mutation | None:
    """Add a generic formal without default: MAJOR."""
    if type(item).__name__ != "GenericPackageDecl":
        return None
    decls = list(item.f_formal_part.f_decls)
    if decls:
        _, end = t.span(decls[-1])
        new = t.replace(end, end, f"\n   {FORMAL} : Positive;")
    else:
        start, end = t.span(item.f_formal_part)
        new = t.replace(start, end, f"generic\n   {FORMAL} : Positive;")
    return Mutation("generic_formal_required", new, "MAJOR",
                    "generic_formal", FORMAL,
                    "Generic formal without default added")


def add_abstract_primitive(t: _Text, item: object,
                           rng: random.Random) -> Mutation | None:
    """
    Add a primitive that type extensions must override, right after the
    type: an abstract procedure of an interface or abstract type, else a
    function with a controlling result. MAJOR (codebook C9).
    """
    del item                    # the detector classifies the types
    types = root_tagged_types(t.text)
    if not types:
        return None
    d, abstract = rng.choice(types)
    name = d.f_name.text
    _, end = t.span(d)
    if abstract:
        decl = f"procedure {ADDED_OP} (Self : {name}) is abstract;"
    else:
        decl = f"function {ADDED_OP} return {name};"
    return Mutation("add_abstract_primitive",
                    t.replace(end, end, f"\n{_indent(t, d)}{decl}"),
                    "MAJOR", "declaration_added", ADDED_OP,
                    f"Primitive {ADDED_OP} of {name} added: type "
                    "extensions must override it")


OPERATORS: dict[str, Operator] = {
    "remove_subprogram": remove_subprogram,
    "add_subprogram": add_subprogram,
    "mode_in_to_in_out": mode_in_to_in_out,
    "add_defaulted_param": add_defaulted_param,
    "add_required_param": add_required_param,
    "change_param_type": change_param_type,
    "narrow_subtype": narrow_subtype,
    "add_pre": add_pre,
    "add_post": add_post,
    "mark_obsolescent": mark_obsolescent,
    "private_part_only": private_part_only,
    "generic_formal_required": generic_formal_required,
    # Appended last: earlier operators draw the same pairs as in v0
    "add_abstract_primitive": add_abstract_primitive,
}


def mutate(text: str, operator: str, rng: random.Random
           ) -> Mutation | None:
    """Apply one operator to a spec; None when not applicable."""
    item = parse_package(text)
    if item is None:
        return None
    mutation = OPERATORS[operator](_Text(text), item, rng)
    if mutation is None or mutation.new_text == text:
        return None
    if parse_package(mutation.new_text) is None:
        return None
    return mutation
