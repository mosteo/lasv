"""
Rule-based detector of API changes between two versions of an Ada spec,
built on Libadalang's syntax tree (no name resolution).

It only rules where a rule is sound whatever the rest of the program
looks like, and abstains on every other difference, which is then left
to a model or a human:

- a visible declaration removed: MAJOR (clients naming it break);
- a visible declaration added: minor;
- a subprogram with a single overload in both versions:
  - only trailing parameters with defaults added: minor;
  - a parameter added without default, or removed: MAJOR (calls with
    the old arity break);
  - a parameter mode changed from "in" to "out"/"in out": MAJOR (calls
    passing an expression break);
  - parameters renamed, types and modes unchanged: MAJOR (calls using
    named association break);
- generic formals: one removed, or added without default: MAJOR; added
  with a default: minor;
- anything else that differs (parameter or result types, which may be
  compatible subtypes; type definitions; aspects; default values;
  pragmas; representation clauses): abstain.

The private part is never looked at.
"""
from dataclasses import dataclass, field

import libadalang as lal

from lasv.specs import cosmetic_key

# Subprogram-like declarations whose profile is compared
SUBP_KINDS = ("SubpDecl", "AbstractSubpDecl", "NullSubpDecl",
              "ExprFunction", "SubpRenamingDecl", "SubpBodyStub",
              "AbstractFormalSubpDecl", "ConcreteFormalSubpDecl")


@dataclass
class Change:
    """One ruled change."""
    severity: str          # "MAJOR" or "minor"
    line: int
    col: int
    entity: str
    category: str
    description: str


@dataclass
class Detection:
    """Ruled changes and abstentions for one spec pair."""
    changes: list[Change] = field(default_factory=list)
    abstained: list[str] = field(default_factory=list)

    @property
    def settled(self) -> bool:
        """True when every difference was ruled on."""
        return not self.abstained

    @property
    def decisive(self) -> bool:
        """
        True when the spec's verdict is known: every difference was
        ruled on, or a MAJOR change was found (nothing the abstentions
        hide can rank higher).
        """
        return self.settled or any(c.severity == "MAJOR"
                                   for c in self.changes)


@dataclass
class _Entry:
    """A visible declaration (or one overload of a subprogram)."""
    kind: str
    text: str              # cosmetic normal form of the declaration
    node: object
    params: list | None = None   # [(name, mode, type, has_default)]
    result: str | None = None
    has_default: bool = False    # for generic formals


def _norm(text: str) -> str:
    return cosmetic_key(text)


def _params(spec: object) -> tuple[list, str | None]:
    """Parameters (one per name) and result of a subprogram spec."""
    params = []
    profile = spec.f_subp_params
    if profile is not None:
        for p in profile.f_params:
            mode = _norm(p.f_mode.text) if p.f_mode is not None else ""
            mode = mode or "in"
            ptype = _norm(p.f_type_expr.text)
            default = p.f_default_expr is not None
            for name in p.f_ids:
                params.append((_norm(name.text), mode, ptype, default))
    result = spec.f_subp_returns
    return params, (_norm(result.text) if result is not None else None)


def _subp_spec(node: object) -> object | None:
    """The subprogram spec of a subprogram-like declaration, if any."""
    for attr in ("f_subp_spec",):
        spec = getattr(node, attr, None)
        if spec is not None:
            return spec
    return None


def _defining_names(node: object) -> list[str]:
    """Names a declaration defines; none for clauses and pragmas."""
    try:
        return [_norm(n.text) for n in node.p_defining_names]
    except (AttributeError, lal.PropertyError):
        return []


def _collect(decls: object, prefix: str,
             into: dict[str, list[_Entry]],
             anonymous: list[str]) -> None:
    """Visible declarations of a declarative part, recursing into nested
    package specs (their public parts only)."""
    for d in decls:
        kind = type(d).__name__
        if kind == "PackageDecl":
            name = prefix + _norm(d.f_package_name.text)
            into.setdefault(name, []).append(
                _Entry(kind, "package", d))
            _collect(d.f_public_part.f_decls, name + ".", into, anonymous)
            continue
        names = _defining_names(d)
        if not names:
            # Pragmas, use clauses, representation clauses...
            anonymous.append(_norm(d.text))
            continue
        spec = _subp_spec(d) if kind in SUBP_KINDS else None
        for name in names:
            entry = _Entry(kind, _norm(d.text), d)
            if spec is not None:
                entry.params, entry.result = _params(spec)
            into.setdefault(prefix + name, []).append(entry)


def _formal_has_default(kind: str, text: str) -> bool:
    """
    Whether a generic formal may be omitted from an instantiation:
    objects with ":= default", subprograms with "is <>", "is null" or
    "is Name", types with an Ada 2022 "or use" default.
    """
    if kind == "GenericFormalObjDecl":
        return ":=" in text
    if kind == "GenericFormalSubpDecl":
        return " is " in text.split(" return ")[-1] or text.endswith(
            "is <>;") or " is null" in text
    if kind == "GenericFormalTypeDecl":
        return " or use " in text
    return False


def _formals(item: object) -> dict[str, _Entry]:
    """Generic formals by name, with whether each has a default."""
    formals: dict[str, _Entry] = {}
    part = getattr(item, "f_formal_part", None)
    if part is None:
        return formals
    for d in part.f_decls:
        text = _norm(d.text)
        has_default = _formal_has_default(type(d).__name__, text)
        names = _defining_names(d)
        for name in names or [text]:
            formals[name] = _Entry(type(d).__name__, text, d,
                                   has_default=has_default)
    return formals


@dataclass
class _Unit:
    """Public view of a library unit."""
    kind: str
    name: str
    formals: dict[str, _Entry]
    decls: dict[str, list[_Entry]]
    anonymous: list[str]
    whole: str = ""          # for units without a public part


def _parse(text: str, filename: str) -> _Unit | None:
    """Public view of a spec, or None when it cannot be parsed."""
    context = lal.AnalysisContext()
    unit = context.get_from_buffer(filename, text.encode("utf-8"))
    if unit.diagnostics or unit.root is None:
        return None
    body = unit.root.f_body
    item = getattr(body, "f_item", None)
    if item is None:
        return None
    kind = type(item).__name__
    package = item.f_package_decl if kind == "GenericPackageDecl" else item
    decls: dict[str, list[_Entry]] = {}
    anonymous: list[str] = []
    if type(package).__name__ in ("PackageDecl", "GenericPackageInternal"):
        _collect(package.f_public_part.f_decls, "", decls, anonymous)
        name = _norm(package.f_package_name.text)
        return _Unit(kind, name, _formals(item), decls, anonymous)
    return _Unit(kind, "", _formals(item), {}, [], whole=_norm(item.text))


def _pos(entry: _Entry) -> tuple[int, int]:
    start = entry.node.sloc_range.start
    return start.line, start.column


def _compare_subp(name: str, old: _Entry, new: _Entry,
                  result: Detection) -> None:
    """Rules for a subprogram with one overload in both versions."""
    line, col = _pos(new)
    if old.params is None or new.params is None or old.result != new.result:
        result.abstained.append(f"{name}: profile or result changed")
        return
    common = min(len(old.params), len(new.params))
    if old.params[:common] == new.params[:common]:
        extra_new = new.params[common:]
        extra_old = old.params[common:]
        if extra_new and all(p[3] for p in extra_new) and not extra_old:
            result.changes.append(Change(
                "minor", line, col, name, "defaulted_parameter",
                "Trailing parameter(s) with default added"))
            return
        if extra_new or extra_old:
            what = "added without default" if extra_new else "removed"
            result.changes.append(Change(
                "MAJOR", line, col, name, "parameter_type",
                f"Parameter {what}: calls with the old arity break"))
            return
    if len(old.params) == len(new.params):
        same_but_mode = all(
            o[0] == n[0] and o[2] == n[2] and o[3] == n[3]
            for o, n in zip(old.params, new.params))
        mode_out = any(o[1] == "in" and n[1] != "in"
                       for o, n in zip(old.params, new.params))
        if same_but_mode and mode_out:
            result.changes.append(Change(
                "MAJOR", line, col, name, "parameter_mode",
                "Parameter mode changed from in: calls passing an "
                "expression break"))
            return
        renamed_only = all(
            o[1:] == n[1:] for o, n in zip(old.params, new.params)) and \
            any(o[0] != n[0] for o, n in zip(old.params, new.params))
        if renamed_only:
            result.changes.append(Change(
                "MAJOR", line, col, name, "other",
                "Parameter renamed: calls using named association break"))
            return
    result.abstained.append(f"{name}: declaration changed")


def detect(old_text: str, new_text: str,
           filename: str = "unit.ads") -> Detection:
    """Rule on the public API changes between two spec texts."""
    result = Detection()
    old, new = _parse(old_text, filename), _parse(new_text, filename)
    if old is None or new is None:
        result.abstained.append("parse error")
        return result
    if old.kind != new.kind or old.name != new.name or \
            old.whole != new.whole:
        result.abstained.append("unit kind, name or declaration changed")
        return result

    for name in sorted(set(old.formals) | set(new.formals)):
        o, n = old.formals.get(name), new.formals.get(name)
        if n is None:
            line, col = _pos(o)
            result.changes.append(Change(
                "MAJOR", line, col, name, "generic_formal",
                "Generic formal removed"))
        elif o is None:
            line, col = _pos(n)
            if n.has_default:
                result.changes.append(Change(
                    "minor", line, col, name, "generic_formal",
                    "Generic formal with default added"))
            else:
                result.changes.append(Change(
                    "MAJOR", line, col, name, "generic_formal",
                    "Generic formal without default added"))
        elif o.text != n.text:
            result.abstained.append(f"{name}: generic formal changed")

    for name in sorted(set(old.decls) | set(new.decls)):
        o_list, n_list = old.decls.get(name, []), new.decls.get(name, [])
        if not n_list:
            line, col = _pos(o_list[0])
            result.changes.append(Change(
                "MAJOR", line, col, name, "declaration_removed",
                "Visible declaration removed"))
            continue
        if not o_list:
            line, col = _pos(n_list[0])
            result.changes.append(Change(
                "minor", line, col, name, "declaration_added",
                "Visible declaration added"))
            continue
        o_texts = sorted(e.text for e in o_list)
        n_texts = sorted(e.text for e in n_list)
        if o_texts == n_texts:
            continue
        if len(o_list) == 1 and len(n_list) == 1 and \
                o_list[0].params is not None and \
                n_list[0].params is not None:
            _compare_subp(name, o_list[0], n_list[0], result)
        else:
            result.abstained.append(f"{name}: declaration changed")

    if sorted(old.anonymous) != sorted(new.anonymous):
        result.abstained.append("pragmas, use or representation clauses")
    return result
