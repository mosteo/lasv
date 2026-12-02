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
