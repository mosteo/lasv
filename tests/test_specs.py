"""Reading, normalization and content comparison of specs."""
# pylint: disable=missing-function-docstring
import json

import pytest
from conftest import write

from lasv import specs
from lasv.specs import SpecStatus


def test_read_spec_falls_back_to_latin1(tmp_path):
    path = write(tmp_path / "a.ads", "--  Año\npackage A is end A;\n",
                 encoding="latin-1")
    assert specs.read_spec(path).startswith("--  Año")


def test_read_spec_is_verbatim(tmp_path):
    text = "package A is\n   X : Integer;\nend A;\n"
    path = write(tmp_path / "a.ads", text)
    assert specs.read_spec(path) == text


def test_strip_comments_keeps_lines_and_literals():
    text = ('package A is  -- comment\n'
            '   S : String := "a -- b"; -- real comment\n'
            "   C : Character := '-';\n"
            '   Q : String := """--""";\n'
            'end A;\n')
    stripped = specs.strip_comments(text)
    assert stripped.count("\n") == text.count("\n")
    assert '"a -- b";' in stripped
    assert "real comment" not in stripped
    assert "'-';" in stripped
    assert '"""--""";' in stripped
    assert "comment" not in stripped.splitlines()[0]


def test_cosmetic_key_ignores_case_comments_layout():
    old = "package A is\n   procedure P (X : Integer);\nend A;\n"
    new = ("PACKAGE a IS  -- reformatted\n\n"
           "   procedure p\n     (x : integer);\nend a;\n")
    assert specs.cosmetic_key(old) == specs.cosmetic_key(new)


def test_cosmetic_key_keeps_string_case():
    old = 'package A is\n   S : constant String := "Hello";\nend A;\n'
    new = 'package A is\n   S : constant String := "HELLO";\nend A;\n'
    assert specs.cosmetic_key(old) != specs.cosmetic_key(new)


def _pair(tmp_path, old: str, new: str) -> tuple[str, str]:
    return (write(tmp_path / "old" / "a.ads", old),
            write(tmp_path / "new" / "a.ads", new))


def test_identical_and_cosmetic_need_no_model(tmp_path, context):
    old, new = _pair(tmp_path, "package A is end A;\n",
                     "package A is end A;\n")
    result = specs.compare_spec_content(context, "c", "1.1.0", "x", old, new)
    assert result.status == SpecStatus.IDENTICAL
    old, new = _pair(tmp_path, "package A is end A;\n",
                     "PACKAGE A IS -- x\nEND A;\n")
    result = specs.compare_spec_content(context, "c", "1.1.0", "x", old, new)
    assert result.status == SpecStatus.COSMETIC


def test_real_change_without_model(tmp_path, context):
    old, new = _pair(tmp_path, "package A is end A;\n",
                     "package A is X : Integer; end A;\n")
    result = specs.compare_spec_content(context, "c", "1.1.0", "x", old, new)
    assert result.status == SpecStatus.NO_MODEL
    assert not result.sent_to_llm


def test_model_gets_configured_prompt_and_stripped_text(
        tmp_path, context, monkeypatch):
    calls = []

    def fake_query(model, old, new, prompt_name, endpoint=None):
        calls.append((model, old, new, prompt_name, endpoint))
        return ("Preamble the parser ignores\n"
                "minor (2, 4): New object X\n"), specs.llm.LlmUsage(10, 5, 0.1)

    monkeypatch.setattr(specs.llm, "query_model", fake_query)
    context.model = "some/model"
    context.prompt_name = "handheld"
    context.start_diagnosis("c", "1.1.0", "an")
    old, new = _pair(tmp_path, "package A is -- c\nend A;\n",
                     "package A is -- c\n   X : Integer;\nend A;\n")
    result = specs.compare_spec_content(context, "c", "1.1.0", "an",
                                        old, new)
    assert result.status == SpecStatus.SENT
    assert result.has_minor and not result.has_major
    assert calls[0][3] == "handheld"
    assert "-- c" not in calls[0][2]
    changes = context.get_diagnosis("c", "1.1.0", "an")["changes"]
    assert changes[0]["severity"] == "minor"


def test_spec_too_large_for_the_model_is_skipped(tmp_path, context,
                                                  monkeypatch):
    monkeypatch.setattr(specs.llm, "query_model", None)   # never called
    context.model = "some/model"
    budget = specs.llm.estimate_tokens(context.prompt_name, "", "")
    # A window that leaves room for the prompt alone, not the specs
    context.endpoints["some/model"] = specs.llm.Endpoint(
        context_tokens=budget + specs.llm.REPLY_RESERVE_TOKENS)
    old, new = _pair(tmp_path, "package A is end A;\n",
                     "package A is X : Integer; end A;\n")
    context.start_diagnosis("c", "1.1.0", "x")
    result = specs.compare_spec_content(context, "c", "1.1.0", "x", old, new)
    assert result.status == SpecStatus.TOO_LARGE
    assert context.get_diagnosis("c", "1.1.0", "x")["too_large"]["a.ads"]


def test_input_budget_and_estimate():
    endpoint = specs.llm.Endpoint(context_tokens=100_000,
                                  params={"max_tokens": 20_000})
    assert endpoint.input_budget() == 80_000
    assert specs.llm.Endpoint().input_budget() == (
        specs.llm.DEFAULT_CONTEXT_TOKENS - specs.llm.REPLY_RESERVE_TOKENS)
    small = specs.llm.estimate_tokens("structured", "a" * 300, "b" * 300)
    big = specs.llm.estimate_tokens("structured", "a" * 3000, "b" * 300)
    assert big - small == 2700 / specs.llm.CHARS_PER_TOKEN
    # Structured requests are sized with their line numbers
    old, new = specs.model_input("structured", "X; -- c\n", "Y;\n")
    assert (old, new) == ("   1| X;\n", "   1| Y;\n")


def test_parse_reply_tolerates_format_variations():
    reply = ("MAJOR (22,1): removed constant Default_Port\n"
             "- **minor** ( 3 , 4 ) : added Peek\n"
             "NONE\n")
    changes, unparsed = specs.parse_reply(reply)
    assert [c[:3] for c in changes] == [("MAJOR", 22, 1), ("minor", 3, 4)]
    assert unparsed == 0


def test_unparseable_reply_is_suspect(tmp_path, context, monkeypatch):
    monkeypatch.setattr(specs.llm, "query_model",
                        lambda *a: ("The API changed a lot.",
                                    specs.llm.LlmUsage(1, 1, 0.0)))
    context.model = "some/model"
    context.start_diagnosis("c", "1.1.0", "an")
    old, new = _pair(tmp_path, "package A is end A;\n",
                     "package A is X : Integer; end A;\n")
    result = specs.compare_spec_content(context, "c", "1.1.0", "an",
                                        old, new)
    assert result.status == SpecStatus.SUSPECT


def test_parse_json_reply_validates():
    good = ('{"changes": [{"severity": "MAJOR", "line": 3, "col": 4, '
            '"entity": "Push", "category": "parameter_mode", '
            '"description": "X now in out"}]}')
    assert specs.parse_json_reply(good)[0][0][:3] == ("MAJOR", 3, 4)
    assert specs.parse_json_reply("```json\n" + good + "\n```")
    assert specs.parse_json_reply('{"changes": []}') == ([], False)
    for bad in ("MAJOR (1, 2): x", '{"changes": [{"severity": "major", '
                '"line": 1, "col": 1, "category": "other"}]}',
                '{"changes": [{"severity": "MAJOR", "line": 1, "col": 1, '
                '"category": "nonsense"}]}'):
        try:
            specs.parse_json_reply(bad)
            assert False, bad
        except specs.ReplyError:
            pass


def test_structured_prompt_retries_once(tmp_path, context, monkeypatch):
    replies = ["not json",
               '{"changes": [{"severity": "minor", "line": 2, "col": 4, '
               '"entity": "X", "category": "declaration_added", '
               '"description": "New object X"}]}']
    sent = []

    def fake_query(_model, _old, new, _prompt_name, _endpoint=None):
        sent.append(new)
        return replies[len(sent) - 1], specs.llm.LlmUsage(1, 1, 0.0)

    monkeypatch.setattr(specs.llm, "query_model", fake_query)
    context.model = "some/model"
    context.prompt_name = "structured"
    context.start_diagnosis("c", "1.1.0", "an")
    old, new = _pair(tmp_path, "package A is\nend A;\n",
                     "package A is\n   X : Integer;\nend A;\n")
    result = specs.compare_spec_content(context, "c", "1.1.0", "an",
                                        old, new)
    assert result.status == SpecStatus.SENT and result.has_minor
    assert sent[0].startswith("   1| package A is")
    change = context.get_diagnosis("c", "1.1.0", "an")["changes"][0]
    assert change["entity"] == "X"
    assert change["category"] == "declaration_added"
    assert len(context.get_diagnosis("c", "1.1.0", "an")["queries"]) == 2


def test_structured_prompt_gives_up_as_suspect(tmp_path, context,
                                               monkeypatch):
    monkeypatch.setattr(specs.llm, "query_model", lambda *a: (
        "still not json", specs.llm.LlmUsage(1, 1, 0.0)))
    context.model = "some/model"
    context.prompt_name = "structured"
    context.start_diagnosis("c", "1.1.0", "an")
    old, new = _pair(tmp_path, "package A is end A;\n",
                     "package A is X : Integer; end A;\n")
    result = specs.compare_spec_content(context, "c", "1.1.0", "an",
                                        old, new)
    assert result.status == SpecStatus.SUSPECT


def test_context_clause_removal_is_recorded_not_a_change(
        tmp_path, context):
    old, new = _pair(tmp_path,
                     "with Ada.Containers;\nuse type X.T;\n"
                     "package A is end A;\n",
                     "package A is end A;\n")
    context.start_diagnosis("c", "1.1.0", "an")
    result = specs.compare_spec_content(context, "c", "1.1.0", "an",
                                        old, new)
    assert result.status == SpecStatus.NO_MODEL
    assert not (result.has_major or result.has_minor)
    assert context.get_diagnosis("c", "1.1.0", "an")["context_removed"] \
        == {"a.ads": ["use:x.t", "with:ada.containers"]}


def test_context_clauses_parse():
    text = ("with A.B, C; -- x\nlimited with D;\nprivate with E;\n"
            "use type F.T;\nprivate generic\n   with procedure P;\n"
            "package G is end G;\n")
    assert specs.context_clauses(text) == {
        "with:a.b", "with:c", "with:d", "with:e", "use:f.t"}


def test_provider_context_rejection_is_too_large(tmp_path, context,
                                                 monkeypatch):
    def reject(*_args):
        raise specs.llm.ContextTooLong("HTTP 400: maximum context length")

    monkeypatch.setattr(specs.llm, "query_model", reject)
    context.model = "some/model"
    old, new = _pair(tmp_path, "package A is end A;\n",
                     "package A is X : Integer; end A;\n")
    context.start_diagnosis("c", "1.1.0", "x")
    result = specs.compare_spec_content(context, "c", "1.1.0", "x", old, new)
    assert result.status == SpecStatus.TOO_LARGE
    assert "maximum context" in context.get_diagnosis(
        "c", "1.1.0", "x")["too_large"]["a.ads"]
    assert specs.llm.CONTEXT_ERROR.search(
        "This endpoint's maximum context length is 131072 tokens")
    assert not specs.llm.CONTEXT_ERROR.search("Invalid API key")


def test_reply_missing_only_closing_brackets_is_repaired():
    item = ('{"severity": "MAJOR", "line": 36, "col": 5, "entity": "E", '
            '"category": "type_definition", "description": "x [y] {z}"}')
    # Seen live: complete but for the final brace
    changes, repaired = specs.parse_json_reply(
        '{"changes": [ ' + item + ' ]\n')
    assert repaired and changes[0][4] == "E"
    assert specs.parse_json_reply('{"changes": [' + item)[1]
    # Cut inside an item, a string or after a comma: not repaired
    for bad in ('{"changes": [' + item[:-1],
                '{"changes": [' + item[:40],
                '{"changes": [' + item + ',',
                '{"changes": [' + item + '}]'):
        with pytest.raises(specs.ReplyError):
            specs.parse_json_reply(bad)
    assert specs.close_json('{"a": 1}') is None


def test_repaired_reply_is_recorded(tmp_path, context, monkeypatch):
    reply = ('{"changes": [{"severity": "minor", "line": 1, "col": 1, '
             '"entity": "X", "category": "declaration_added", '
             '"description": "X added"}]')
    monkeypatch.setattr(specs.llm, "query_model", lambda *a: (
        reply, specs.llm.LlmUsage(1, 1, 0.0, finish_reason="stop")))
    context.model = "some/model"
    context.prompt_name = "structured"
    old, new = _pair(tmp_path, "package A is end A;\n",
                     "package A is X : Integer; end A;\n")
    context.start_diagnosis("c", "1.1.0", "x")
    result = specs.compare_spec_content(context, "c", "1.1.0", "x", old, new)
    diag = context.get_diagnosis("c", "1.1.0", "x")
    assert result.status == SpecStatus.SENT and result.has_minor
    assert diag["replies_repaired"] == 1 and diag["queries"][0]["repaired"]


def test_request_asks_for_zdr_and_empty_reply_is_none_of_an_error(
        monkeypatch):
    sent = {}

    class Reply:     # pylint: disable=too-few-public-methods
        """A successful HTTP reply without content."""
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {"choices": [{"message": {"content": None},
                                 "finish_reason": "length"}]}

    def post(url, headers, data, timeout):  # pylint: disable=unused-argument
        sent.update(json.loads(data))
        return Reply()

    monkeypatch.setattr(specs.llm.requests, "post", post)
    reply, usage = specs.llm.query_model("m", "a", "b", "structured")
    assert sent["provider"] == {"zdr": True, "require_parameters": True}
    assert reply == "" and usage.truncated


def test_empty_cut_reply_is_suspect_without_retry(tmp_path, context,
                                                  monkeypatch):
    calls = []

    def fake_query(*_args):
        calls.append(1)
        return "", specs.llm.LlmUsage(10, 5, 0.1, finish_reason="length")

    monkeypatch.setattr(specs.llm, "query_model", fake_query)
    context.model = "some/model"
    context.start_diagnosis("c", "1.1.0", "x")
    old, new = _pair(tmp_path, "package A is end A;\n",
                     "package A is X : Integer; end A;\n")
    result = specs.compare_spec_content(context, "c", "1.1.0", "x", old, new)
    assert result.status == SpecStatus.SUSPECT and len(calls) == 1


@pytest.mark.parametrize("prompt,calls", [("handheld", 1),
                                          ("structured", 2)])
def test_empty_finished_reply_is_never_no_changes(tmp_path, context,
                                                  monkeypatch, prompt,
                                                  calls):
    made = []

    def fake_query(*_args):
        made.append(1)
        return "", specs.llm.LlmUsage(10, 5, 0.1, finish_reason="stop")

    monkeypatch.setattr(specs.llm, "query_model", fake_query)
    context.model = "some/model"
    context.prompt_name = prompt
    context.start_diagnosis("c", "1.1.0", "x")
    old, new = _pair(tmp_path, "package A is end A;\n",
                     "package A is X : Integer; end A;\n")
    result = specs.compare_spec_content(context, "c", "1.1.0", "x", old, new)
    assert result.status == SpecStatus.SUSPECT and len(made) == calls
