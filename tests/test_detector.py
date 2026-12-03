"""Rule-based detector on Libadalang."""
# pylint: disable=missing-function-docstring
from lasv.detector import detect

BASE = """package A is
   procedure P (X : Integer);
   function F (X : Integer) return Integer;
   type T is range 1 .. 10;
   C : constant Integer := 1;
private
   Hidden : Integer;
end A;
"""


def _with(old: str, new: str) -> str:
    assert old in BASE
    return BASE.replace(old, new)


def _changes(new: str, old: str = BASE):
    result = detect(old, new)
    return [(c.severity, c.entity, c.category) for c in result.changes], \
        result.abstained


def test_identical_and_private_changes_are_nothing():
    assert _changes(BASE) == ([], [])
    assert _changes(_with("Hidden : Integer;", "Hidden : Float;")) == \
        ([], [])


def test_removed_and_added_declarations():
    changes, abstained = _changes(_with(
        "   C : constant Integer := 1;\n", "   D : Boolean;\n"))
    assert ("MAJOR", "c", "declaration_removed") in changes
    assert ("minor", "d", "declaration_added") in changes
    assert not abstained


def test_trailing_default_parameter_is_minor():
    changes, abstained = _changes(_with(
        "procedure P (X : Integer);",
        "procedure P (X : Integer; Y : Boolean := False);"))
    assert changes == [("minor", "p", "defaulted_parameter")]
    assert not abstained


def test_parameter_without_default_is_major():
    changes, _ = _changes(_with(
        "procedure P (X : Integer);",
        "procedure P (X : Integer; Y : Boolean);"))
    assert changes == [("MAJOR", "p", "parameter_type")]


def test_mode_from_in_is_major():
    changes, _ = _changes(_with(
        "procedure P (X : Integer);", "procedure P (X : in out Integer);"))
    assert changes == [("MAJOR", "p", "parameter_mode")]


def test_type_change_abstains():
    changes, abstained = _changes(_with(
        "procedure P (X : Integer);", "procedure P (X : Natural);"))
    assert not changes and abstained
    changes, abstained = _changes(_with(
        "type T is range 1 .. 10;", "type T is range 1 .. 5;"))
    assert not changes and abstained


def test_contract_change_abstains():
    changes, abstained = _changes(_with(
        "procedure P (X : Integer);",
        "procedure P (X : Integer) with Pre => X > 0;"))
    assert not changes and abstained


def test_casing_and_comments_are_nothing():
    assert _changes(_with("procedure P (X : Integer);",
                          "PROCEDURE p (x : INTEGER); -- note")) == ([], [])


def test_nested_package_declarations():
    old = ("package A is\n   package N is\n      procedure Q;\n"
           "   end N;\nend A;\n")
    new = "package A is\n   package N is\n   end N;\nend A;\n"
    changes, _ = _changes(new, old)
    assert changes == [("MAJOR", "n.q", "declaration_removed")]


def test_generic_formals():
    old = ("generic\n   type T is private;\npackage G is\n"
           "   procedure P;\nend G;\n")
    new_default = ("generic\n   type T is private;\n"
                   "   with function Image (X : T) return String is <>;\n"
                   "package G is\n   procedure P;\nend G;\n")
    new_plain = ("generic\n   type T is private;\n   Size : Positive;\n"
                 "package G is\n   procedure P;\nend G;\n")
    assert _changes(new_default, old)[0] == [
        ("minor", "image", "generic_formal")]
    assert _changes(new_plain, old)[0] == [
        ("MAJOR", "size", "generic_formal")]
    assert _changes(old, new_plain)[0] == [
        ("MAJOR", "size", "generic_formal")]


def test_parse_error_abstains():
    _, abstained = _changes("package A is procedure end A;")
    assert abstained == ["parse error"]


def test_parameter_rename_is_major():
    changes, _ = _changes(_with(
        "procedure P (X : Integer);", "procedure P (Y : Integer);"))
    assert changes == [("MAJOR", "p", "other")]


def test_use_type_clause_does_not_crash():
    changes, abstained = _changes(_with(
        "   C : constant Integer := 1;\n",
        "   C : constant Integer := 1;\n   use type Interfaces.C.int;\n"))
    assert not changes and abstained


TAGGED = """package B is
   type I is interface;
   type J is interface and I;
   type R is abstract tagged null record;
   type D is new R with null record;
   type U is range 1 .. 9;
   type C is tagged null record;
   subtype S is C;
   subtype V is U range 1 .. 5;
   procedure Old (X : I) is abstract;
end B;
"""


def _added(decls: str) -> tuple[list, list]:
    return _changes(TAGGED.replace("end B;", decls + "\nend B;"), TAGGED)


def test_primitives_extensions_must_override_are_major():
    # Codebook C9: every client type extension stops compiling
    for decl in ("procedure N (X : I) is abstract;",
                 "procedure N (X : access R) is abstract;",
                 "function N return R;",
                 "function N (Y : Integer) return not null access R;",
                 "not overriding function N return D;",
                 "function N return S;"):     # subtype of tagged C
        changes, abstained = _added(decl)
        assert changes == [("MAJOR", "n", "declaration_added")], decl
        assert not abstained


def test_compatible_primitives_stay_minor():
    for decl in ("procedure N (X : I) is null;",
                 "procedure N (X : R);",
                 "function N (X : R) return Integer;",
                 "function N return R'Class;",
                 "overriding function N return D;",
                 "function N return U;",
                 "function N return V;"):     # subtype of an untagged
        changes, abstained = _added(decl)
        assert changes == [("minor", "n", "declaration_added")], decl
        assert not abstained


def test_primitives_the_syntax_cannot_settle_abstain():
    for decl in ("procedure N (X : J) is abstract;",   # may override
                 "function N return D;",               # may override
                 "overriding procedure N (X : D) is abstract;",
                 "function N (X : U; Y : U) return U is abstract;"):
        changes, abstained = _added(decl)
        assert changes == [] and abstained, decl


def test_full_views_and_comments_do_not_mislead():
    old = """package Q is
   type T is tagged private;
   type W is tagged private;
   type Rec is record  --  not tagged: a new interface with fields
      X : Integer;
   end record;
private
   type T is tagged null record;
   type W is new T with null record;
end Q;
"""
    def added(decl):
        new = old.replace("private\n", decl + "\nprivate\n", 1)
        return _changes(new, old)
    assert added("function N return T;")[0] == \
        [("MAJOR", "n", "declaration_added")]
    assert added("function N return W;")[0] == []    # may override
    assert added("function N return Rec;")[0] == \
        [("minor", "n", "declaration_added")]


def test_primitives_of_types_new_in_the_release_are_minor():
    # No client can have extended a type the old version lacked
    old = "package Q is\n   procedure X;\nend Q;\n"
    new = old.replace("end Q;", "   type W is tagged private;\n"
                      "   function Create return W;\n"
                      "   type I is interface;\n"
                      "   procedure Run (Self : I) is abstract;\n"
                      "private\n   type W is tagged null record;\n"
                      "end Q;")
    changes, abstained = _changes(new, old)
    assert not abstained
    assert {c[0] for c in changes} == {"minor"}


def test_task_types_and_instances():
    for decl, expected in (
            ("function N return W;", ("minor", [])),   # task type
            ("function N is new G (Integer);", ("minor", [])),
            ("function N is new G (C);", None),         # may be primitive
            ("procedure N is new Local_G;", None)):     # local generic
        old = TAGGED.replace("end B;", "   task type W;\n"
                             "   generic procedure Local_G;\nend B;")
        changes, abstained = _changes(
            old.replace("end B;", decl + "\nend B;"), old)
        if expected is None:
            assert changes == [] and abstained, decl
        else:
            assert [c[0] for c in changes] == [expected[0]], decl
            assert abstained == expected[1], decl


def test_mutation_targets_exclude_types_the_spec_extends():
    from lasv.detector import root_tagged_types  # pylint: disable=C0415
    spec = """package S is
   type Shape is tagged private;
   type Circle is new Shape with private;
   type Free is tagged null record;
private
   type Shape is tagged null record;
   type Circle is new Shape with null record;
end S;
"""
    assert [d.f_name.text for d, _ in root_tagged_types(spec)] == ["Free"]


def test_mutation_targets_exclude_progenitors_and_subtypes():
    from lasv.detector import root_tagged_types  # pylint: disable=C0415
    spec = """package S is
   type I is interface;
   type R is tagged null record;
   type X is new R and I with null record;
   type K is interface;
   subtype KS is K;
   type Free is tagged null record;
   package Inner is
      type Hidden is tagged private;
   private
      type Hidden is new KS with null record;
   end Inner;
end S;
"""
    assert [d.f_name.text for d, _ in root_tagged_types(spec)] == ["Free"]


def test_instance_of_a_generic_named_by_expanded_name_abstains():
    old = TAGGED.replace("end B;", "   generic function Gen return C;\n"
                         "end B;")
    new = old.replace("end B;", "   function Make is new B.Gen;\nend B;")
    changes, abstained = _changes(new, old)
    assert changes == [] and abstained
