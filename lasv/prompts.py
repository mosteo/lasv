"""
This file contains prompts for the LLMs that perform the semver comparisons
"""

COMMON_OUTPUT = """
For every spec change detected, output only lines strictly adhering to these
formats:

MAJOR (line, col): description
minor (line, col): description

- Use "MAJOR" for backwards incompatible changes.
- Use "minor" for backwards compatible additions or changes.
- (line, col) should be the line and column number in the NEW file.
- "description" must be a brief, one-line explanation of the change.

Do not emit any other text or summary.
"""

DETAILED_INSTRUCTIONS = """
You are an expert Ada programmer and a semantic versioning specialist. Your
task is to compare two versions of an Ada package specification (a .ads file)
to identify changes according to semantic versioning conventions.

You will be provided with the content of the "OLD" version and the "NEW"
version of the specification. Focus ONLY on the public API (declarations
between "package ... is" and "private"). Changes in the private part or body do
not affect the public API contract for clients.

Analyze the differences and classify them as:

- MAJOR: Backwards incompatible changes. Examples: removing or renaming public
  entities, changing types or signatures in a way that breaks existing client
  code.

- minor: Backwards compatible additions or changes. Examples: adding new
  optional subprograms, adding parameters with default values, adding new types.

As the driving criterion, consider whether a client program that compiled and
worked correctly with the OLD spec would still compile and work correctly with
the NEW spec without any changes, given Ada language rules.
"""

# Change categories shared by the JSON reply schema, the labelling
# codebook and the mutation catalogue
CATEGORIES = [
    "declaration_removed", "declaration_added", "parameter_type",
    "parameter_mode", "defaulted_parameter", "generic_formal",
    "type_definition", "subtype_range", "contract_aspect", "renaming",
    "deprecation", "other",
]

STRUCTURED_INSTRUCTIONS = """
You are an expert Ada programmer and a semantic versioning specialist.
Compare the OLD and NEW versions of an Ada library unit specification (a
.ads file) and report every change to its public API.

The public API is the generic formal part (if any) plus the visible part
of the unit: for a package, the declarations between "package ... is" and
its "private" keyword; for a library-level subprogram or renaming, the
whole declaration. The private part is not public: ignore changes there.
Comments have been removed. Lines are prefixed with their number in the
form "NNNN| "; report positions as numbers in NEW (in OLD for removals).

Decide each change by this criterion: would a client that compiled and
worked correctly with OLD still compile and work correctly with NEW,
under Ada rules? If not, its severity is "MAJOR"; if yes but the API
grew or changed compatibly, it is "minor". Rules:

- Removing or renaming a visible entity, or changing a parameter's type,
  mode or order, a function's result type, or a type's definition in a
  way clients can observe, is MAJOR.
- Adding a generic formal without a default is MAJOR; adding one with a
  default is minor.
- Adding a visible declaration is minor. Adding a parameter with a
  default value is minor.
- Except: adding a primitive that every type extension must override is
  MAJOR, since clients' derived types stop compiling: an abstract
  subprogram of a visible tagged type or interface that OLD already
  declares, or a function whose result is such a type (a controlling
  result), unless it overrides an inherited operation. A null procedure
  is minor, and so is any primitive of a type new in NEW.
- Contract aspects: adding or strengthening a Pre, or weakening or
  removing a Post, is MAJOR; weakening or removing a Pre, or adding or
  strengthening a Post, is minor. Tightening a subtype predicate or a
  type invariant on values clients pass in is MAJOR.
- Marking an entity obsolescent (pragma or aspect Obsolescent) is minor.
- A parameter or result type that now comes from another package under
  the same name is not a change (the type was moved; its old package
  either keeps it visible or its removal is reported there).
- Adding or removing with clauses, pragma Inline, or changes that only
  affect binary layout or performance are not changes.
- Casing and layout are never changes (Ada is case-insensitive).

Reply with a single JSON object and nothing else, in this format:

{"changes": [
  {"severity": "MAJOR", "line": 42, "col": 4, "entity": "Push",
   "category": "parameter_mode",
   "description": "Mode of X changed from in to in out"}
]}

- "severity": exactly "MAJOR" or "minor".
- "line", "col": integers, the position of the change.
- "entity": name of the affected declaration.
- "category": one of """ + ", ".join(f'"{c}"' for c in CATEGORIES) + """.
- "description": one short sentence.

An empty list, {"changes": []}, means no API change.
"""


def reply_schema() -> dict:
    """JSON schema of the reply to the structured prompt."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["changes"],
        "properties": {"changes": {"type": "array", "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["severity", "line", "col", "entity", "category",
                         "description"],
            "properties": {
                "severity": {"type": "string", "enum": ["MAJOR", "minor"]},
                "line": {"type": "integer"},
                "col": {"type": "integer"},
                "entity": {"type": "string"},
                "category": {"type": "string", "enum": CATEGORIES},
                "description": {"type": "string"},
            }}}}}


# Prompts whose replies are JSON constrained by reply_schema(), with
# line-numbered specs; the others use the line protocol of COMMON_OUTPUT
JSON_PROMPTS = {"structured"}

INSTRUCTIONS = {
    "simple": """
You are an expert Ada programmer tasked to identify semantic versioning
changes. Compare the "OLD" and "NEW" Ada package specifications. Identify API
changes in the public part (backward compatible "minor" or incompatible
"MAJOR"). Ignore comments, whitespace, and private parts. Consider only
source-level compatibility according to the Ada language, not changes in binary
ABI or calling conventions. Report findings strictly adhering to format
specified below.
""" + COMMON_OUTPUT,

    "detailed": DETAILED_INSTRUCTIONS + COMMON_OUTPUT,

    "handheld": DETAILED_INSTRUCTIONS + """
Assume a GNAT development environment with a compatible toolchain always
available.

Assume all necessary libraries and dependencies are present; focus solely on
the spec content.

Remember that new parameters with default values are backwards compatible.

Remember that Ada is case-insensitive. Casing changes MUST NOT be reported as
changes.

Never report changes that do not affect source-level compatibility. Never
report changes about inlining. Never report as minor changes those that do not
actually change the API contract.

Assume that parameters that come from a different package now, but still have
the same type name, are the same type and thus not a breaking change (they've
just been moved). Example: changing from "Old_Pkg.Type_A" to "New_Pkg.Type_A"
or from "Type_A" to "New_Pkg.Type_A" is NOT a major change, nor a minor change.

In Ada, adding/removing "with" packages is a transparent change, as visibility
for clients is guaranteed not to change nor can ambiguities appear. Thus, this
is neither patch, minor, nor major change.

Changes that MUST be ignored, as they're not relevant for semantic versioning:
- Comments (anything after ' -- ') and whitespace changes.
- Changes in the private parts.
- Changes that affect only binary ABI or calling conventions without changing
the source-level compatibility.
- Changes that affect performance without changing the API contract.
- Inlining hints.

Report your findings strictly adhering to the format specified below.
""" + COMMON_OUTPUT,

    "structured": STRUCTURED_INSTRUCTIONS,
}
