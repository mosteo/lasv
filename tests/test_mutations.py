"""Mutation operators: labels by construction, valid syntax."""
# pylint: disable=missing-function-docstring
import random

import pytest

from lasv.detector import detect
from lasv.mutations import OPERATORS, mutate, parse_package

SPEC = """package Stacks is
   type Stack is private;
   procedure Push (S : in out Stack; X : Integer);
   function Size (S : Stack) return Natural;
   procedure Clear (S : in out Stack; Keep : in Natural);
private
   type Stack is record
      N : Natural := 0;
   end record;
end Stacks;
"""

GENERIC = """generic
   type T is private;
package Boxes is
   procedure Put (X : T);
end Boxes;
"""


SHAPES = """package Shapes is
   type Shape is interface;
   type Circle is tagged record
      R : Float;
   end record;
end Shapes;
"""
SOURCES = {"generic_formal_required": GENERIC,
           "add_abstract_primitive": SHAPES}


@pytest.mark.parametrize("operator", sorted(OPERATORS))
def test_operator_keeps_a_parseable_spec(operator):
    source = SOURCES.get(operator, SPEC)
    mutation = mutate(source, operator, random.Random(1))
    assert mutation is not None, operator
    assert mutation.new_text != source
    assert parse_package(mutation.new_text) is not None
    assert mutation.severity in ("MAJOR", "minor", "none")


def test_detector_agrees_where_it_rules():
    # Operators whose label the detector can rule on soundly
    expected = {"remove_subprogram": "MAJOR", "add_subprogram": "minor",
                "mode_in_to_in_out": "MAJOR",
                "add_defaulted_param": "minor",
                "add_required_param": "MAJOR"}
    for operator, severity in expected.items():
        mutation = mutate(SPEC, operator, random.Random(3))
        result = detect(SPEC, mutation.new_text)
        assert result.settled, (operator, result.abstained)
        assert {c.severity for c in result.changes} == {severity}, operator


def test_private_part_only_is_no_change_for_the_detector():
    mutation = mutate(SPEC, "private_part_only", random.Random(1))
    result = detect(SPEC, mutation.new_text)
    assert not result.changes and result.settled


def test_added_primitive_is_major_for_the_detector():
    for seed in range(4):       # both shapes: abstract and function
        mutation = mutate(SHAPES, "add_abstract_primitive",
                          random.Random(seed))
        result = detect(SHAPES, mutation.new_text)
        assert result.settled, result.abstained
        assert [c.severity for c in result.changes] == ["MAJOR"]
    assert mutate(SPEC, "add_abstract_primitive", random.Random(1)) \
        is None                 # no tagged type to extend
    untagged = SPEC.replace("is record", "is record  -- tagged interface")
    assert mutate(untagged, "add_abstract_primitive",
                  random.Random(1)) is None
