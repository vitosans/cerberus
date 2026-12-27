import json
import tracemalloc
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fakes import codex_meta, codex_user, write_records

from cerberus.conversation import (
    MAX_ASSISTANT_TEXT,
    MAX_CALLS,
    MAX_ERROR,
    MAX_LINE,
    MAX_TURNS,
    MAX_USER_TEXT,
    MAX_WHAT,
    Call,
    Conversation,
    NoConversation,
    Turn,
    read_conversation,
)
from cerberus.models import Session, Tool

STAMP = "2026-12-25T10:00:00.500Z"
WHEN = datetime(2026, 12, 25, 10, 0, 0, 500_000, tzinfo=UTC).timestamp()


@pytest.fixture
def read(tmp_path):
    """Write the records as a session of the tool, and read it."""

    def reading(tool, *records) -> Conversation:
        name = "rollout-2026-12-25T10-00-00-c1" if tool is Tool.CODEX else "s1"
        path = write_records(tmp_path / f"{name}.jsonl", *records)
        return read_conversation(_session(tool, path))

    return reading


@pytest.fixture
def claude(read):
    return lambda *records: read(Tool.CLAUDE, *records)


@pytest.fixture
def codex(read):
    return lambda *records: read(Tool.CODEX, codex_meta(), *records)


def _session(tool, path):
    return Session("s1", tool, path, None, "", 0, 0)


def _user(content, **extra):
    return {"type": "user", "message": {"role": "user", "content": content}, **extra}


def _text(text):
    return {"type": "text", "text": text}


def _assistant(*blocks, **extra):
    message = {"role": "assistant", "content": list(blocks)}
    return {"type": "assistant", "message": message, **extra}


def _use(inputs, call_id="t1", name="Bash"):
    block = {"type": "tool_use", "id": call_id, "name": name, "input": inputs}
    return _assistant(block)


def _result(content, call_id="t1", **extra):
    block = {"type": "tool_result", "tool_use_id": call_id, "content": content}
    return _user([{**block, **extra}])


def _item(kind, **payload):
    return {"type": "response_item", "payload": {"type": kind, **payload}}


def _codex_message(role, *texts, **extra):
    content = [{"type": "output_text", "text": text} for text in texts]
    return _item("message", role=role, content=content, **extra)


def _custom(text="ls", call_id="t1", status="completed"):
    return _item(
        "custom_tool_call", call_id=call_id, name="exec", input=text, status=status
    )


def _function(arguments, call_id="t1", name="shell"):
    return _item("function_call", call_id=call_id, name=name, arguments=arguments)


def _output(output, call_id="t1", kind="custom_tool_call_output"):
    return _item(kind, call_id=call_id, output=output)


def _texts(conversation):
    return [turn.text for turn in conversation.turns]


# Both tools


def test_agy_has_no_conversation(tmp_path):
    with pytest.raises(NoConversation, match="agy"):
        read_conversation(_session(Tool.AGY, tmp_path / "x"))


@pytest.mark.parametrize("tool", [Tool.CLAUDE, Tool.CODEX])
def test_a_missing_file_raises(tool, tmp_path):
    with pytest.raises(OSError):
        read_conversation(_session(tool, tmp_path / "missing.jsonl"))


@pytest.mark.parametrize("records", [(), ("{", "[]", "3", "", "\0", '{"type": []}')])
@pytest.mark.parametrize(
    ("tool", "session_id"), [(Tool.CLAUDE, "s1"), (Tool.CODEX, "c1")]
)
def test_nothing_readable_is_an_empty_conversation(read, tool, session_id, records):
    assert read(tool, *records) == Conversation(
        tool, session_id, None, "", None, (), (), False
    )


@pytest.mark.parametrize("tool", [Tool.CLAUDE, Tool.CODEX])
def test_records_of_the_wrong_shape_are_skipped(read, tool):
    bad = (None, 3, "x", [], [3, None, {}], {"a": 1})
    claude = [_assistant({"type": "tool_use", "name": value}) for value in bad]
    claude += [_use(value, call_id=value) for value in bad]
    claude += [_result("x", None, is_error=True)]
    claude += [{"type": "assistant", "message": value} for value in bad]
    claude += [{"type": "ai-title", "aiTitle": value} for value in bad[:2]]
    claude += [_user([_text("Hi")], timestamp=value, cwd=3) for value in bad]
    codex = [{"type": "response_item", "payload": value} for value in bad]
    codex += [_function(value, call_id=value) for value in bad]
    codex += [_item("local_shell_call", action=value) for value in bad]
    codex += [_output(value) for value in bad]
    codex += [_item("message", role="assistant", content=value) for value in bad]
    codex += [codex_user("Hi")]

    conversation = read(tool, *(claude if tool is Tool.CLAUDE else codex))

    assert "Hi" in _texts(conversation)
    assert not any(call.failed for call in conversation.calls)


@pytest.mark.parametrize(
    ("tool", "user", "assistant"),
    [
        (Tool.CLAUDE, _user, lambda text: _assistant(_text(text))),
        (Tool.CODEX, codex_user, lambda text: _codex_message("assistant", text)),
    ],
)
class TestLimits:
    def test_long_turns_are_cut(self, read, tool, user, assistant):
        found = read(tool, user("u" * 4001), assistant("a" * 1501))

        assert _texts(found) == ["u" * 3999 + "…", "a" * 1499 + "…"]
        assert found.shortened

    def test_turns_at_the_limit_are_whole(self, read, tool, user, assistant):
        texts = ["u" * MAX_USER_TEXT, "a" * MAX_ASSISTANT_TEXT]

        found = read(tool, user(texts[0]), assistant(texts[1]))

        assert _texts(found) == texts
        assert not found.shortened

    def test_as_many_turns_as_allowed_are_whole(self, read, tool, user, assistant):
        found = read(tool, *(user(f"turn {n}") for n in range(MAX_TURNS)))

        assert _texts(found) == [f"turn {n}" for n in range(MAX_TURNS)]
        assert not found.shortened

    def test_the_first_user_turn_and_the_last_ones_stay(
        self, read, tool, user, assistant
    ):
        later = [assistant(f"turn {n}") for n in range(MAX_TURNS + 5)]

        found = read(tool, assistant("Hello"), user("The goal"), *later)

        expected = [f"turn {n}" for n in range(5, MAX_TURNS + 5)]
        assert _texts(found) == ["The goal", *expected]
        assert found.title == "The goal"
        assert found.shortened

    def test_a_huge_line_is_skipped(self, read, tool, user, assistant):
        found = read(tool, user("Hi"), user("x" * MAX_LINE), assistant("Yes"))

        assert _texts(found) == ["Hi", "Yes"]
        assert found.shortened

    def test_a_line_at_the_limit_is_read(self, read, tool, user, assistant):
        line = json.dumps(assistant("Yes"))

        found = read(tool, line + " " * (MAX_LINE - len(line)), user("Hi"))

        assert _texts(found) == ["Yes", "Hi"]
        assert not found.shortened

    def test_a_huge_unfinished_last_line_is_skipped(
        self, tmp_path, tool, user, assistant
    ):
        path = write_records(tmp_path / "s.jsonl", user("Hi"))
        with open(path, "ab") as file:
            file.write(b"x" * (2 * MAX_LINE + 3))

        found = read_conversation(_session(tool, path))

        assert _texts(found) == ["Hi"]
        assert found.shortened


def _large_file(path, *records):
    lines = [json.dumps(record) + "\n" for record in records]
    with open(path, "w") as file:
        for _ in range(1500):
            file.writelines(lines)
    return path


@pytest.mark.parametrize(
    ("tool", "records"),
    [
        (
            Tool.CLAUDE,
            (
                _user("u" * 20_000),
                _assistant(_text("a" * 10_000)),
                _use({"command": "c" * 10_000}),
                _result("e" * 10_000, is_error=True),
                _use({"command": "never answered"}, call_id="t2"),
            ),
        ),
        (
            Tool.CODEX,
            (
                codex_user("u" * 20_000),
                _codex_message("assistant", "a" * 10_000),
                _custom("c" * 10_000),
                _output("Exit code 1 " + "e" * 10_000),
                _custom("never answered", call_id="t2"),
            ),
        ),
    ],
)
def test_memory_does_not_grow_with_the_file(tmp_path, tool, records):
    path = _large_file(tmp_path / "s.jsonl", *records)
    assert path.stat().st_size > 70_000_000

    tracemalloc.start()
    try:
        found = read_conversation(_session(tool, path))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert peak < 5_000_000
    assert len(found.turns) == MAX_TURNS + 1
    assert len(found.calls) == MAX_CALLS


# Claude


def test_claude_turns_are_what_was_typed_and_answered(claude):
    found = claude(
        _user("Injected", isMeta=True),
        _user("<system-reminder>context</system-reminder>"),
        _user([_text("<context>"), _text("Fix it"), {"type": "image"}, _text("Now")]),
        _assistant({"type": "thinking", "thinking": "hm"}),
        _assistant(_text("First"), {"type": "thinking"}, _text("Second")),
        _user("Sub-task", isSidechain=True),
        _assistant(_text("Sub-answer"), isSidechain=True),
        _result("a tool's answer"),
        {"type": "system", "content": "The user and assistant"},
        _user("Thanks", timestamp=STAMP),
    )

    assert found.turns == (
        Turn("user", "Fix it\nNow", None),
        Turn("assistant", "First\n\nSecond", None),
        Turn("user", "Thanks", WHEN),
    )
    assert found.tool is Tool.CLAUDE
    assert found.session_id == "s1"
    assert found.summary is None
    assert not found.shortened


@pytest.mark.parametrize("stamp", ["", "yesterday", 5, None, "2026-12-25T10:00:00"])
def test_a_time_that_does_not_say_when_is_none(claude, stamp):
    assert claude(_user("Hi", timestamp=stamp)).turns[0].when is None


def test_blank_text_is_no_turn(claude, codex):
    assert claude(_assistant(_text(" \n"))).turns == ()
    assert codex(codex_user(" ", kinds=["user.text"])).turns == ()


def test_claude_cwd_is_the_first_recorded(claude):
    found = claude(
        {"type": "attachment", "cwd": "/invented/one"},
        _user("Hi", cwd="/invented/two"),
    )

    assert found.cwd == Path("/invented/one")


@pytest.mark.parametrize(
    ("titles", "expected"),
    [
        ((), "Fix it"),
        (({"type": "ai-title", "aiTitle": "One\n two"},), "One two"),
        (
            (
                {"type": "ai-title", "aiTitle": "Old"},
                {"type": "ai-title", "aiTitle": "New"},
            ),
            "New",
        ),
        (
            (
                {"type": "custom-title", "customTitle": "Mine"},
                {"type": "ai-title", "aiTitle": "New"},
            ),
            "Mine",
        ),
    ],
)
def test_claude_title(claude, titles, expected):
    assert claude(_user("Fix\nit"), *titles).title == expected


def test_claude_latest_compaction_summary_is_no_turn(claude):
    found = claude(
        _user("Hi"),
        _user("Old summary", isCompactSummary=True),
        _user([_text("New"), _text("summary")], isCompactSummary=True),
        _user([], isCompactSummary=True),
    )

    assert found.summary == "New\nsummary"
    assert _texts(found) == ["Hi"]


def test_claude_calls_get_their_own_results(claude):
    found = claude(
        _use({"command": "make\n  test"}, "t1"),
        _use({"command": "ls"}, "t2"),
        _use({"command": "sleep 9"}, "t3"),
        _result("fine", "t2", is_error=False),
        _result("Exit code 2\nno rule", "t1", is_error=True),
        _result("nobody's", "t9", is_error=True),
    )

    assert found.calls == (
        Call("Bash", "make test", True, "Exit code 2\nno rule", ()),
        Call("Bash", "ls", False, "", ()),
        Call("Bash", "sleep 9", False, "", ()),
    )
    assert found.turns == ()


def test_claude_error_text_from_blocks(claude):
    reference = {"type": "tool_reference", "tool_name": "x"}
    blocks = [_text("one"), {"type": "image"}, reference, _text("two")]

    found = claude(_use({"command": "ls"}), _result(blocks, is_error=True))

    assert found.calls[0].error == "one\ntwo"


def test_claude_sidechain_calls_are_ignored(claude):
    assert claude({**_use({"command": "ls"}), "isSidechain": True}).calls == ()


@pytest.mark.parametrize(
    ("inputs", "what", "paths"),
    [
        ({"description": "List", "command": "ls"}, "ls", ()),
        ({"content": "x", "file_path": "/a b.py"}, "/a b.py", ("/a b.py",)),
        ({"pattern": "x", "path": "src"}, "src", ("src",)),
        ({"new_source": "x", "notebook_path": "n.ipynb"}, "n.ipynb", ("n.ipynb",)),
        ({"command": "ls", "path": "src"}, "ls", ("src",)),
        ({"prompt": "p", "url": "https://example.com"}, "https://example.com", ()),
        ({"output_mode": "x", "pattern": "a.*b"}, "a.*b", ()),
        ({"max": 3, "query": "q"}, "q", ()),
        ({"description": "d", "prompt": "p"}, "p", ()),
        ({"kind": "k", "description": "d"}, "d", ()),
        ({"n": 3, "skill": "review", "args": "x"}, "review", ()),
        ({"command": 3, "path": None, "n": 1}, "", ()),
        ({}, "", ()),
    ],
)
def test_claude_what_and_paths(claude, inputs, what, paths):
    assert claude(_use(inputs)).calls == (Call("Bash", what, False, "", paths),)


# Codex


def test_codex_turns_are_what_was_typed_and_answered(codex):
    message = {"type": "user_message", "message": "Fix it"}
    found = codex(
        _codex_message("developer", "Rules"),
        codex_user("# AGENTS.md instructions", "<environment_context>"),
        codex_user("# Title", "injected", kinds=["user.text", "other"]),
        {"type": "event_msg", "payload": message},
        _item("reasoning", summary=[], content="user assistant"),
        _codex_message("assistant", "Looking", phase="commentary"),
        {**_codex_message("assistant", "One", "Two"), "timestamp": STAMP},
        {"type": "turn_context", "payload": {"cwd": "/invented/other"}},
    )

    assert found.turns == (
        Turn("user", "# Title", None),
        Turn("assistant", "Looking", None),
        Turn("assistant", "One\n\nTwo", WHEN),
    )
    assert found.tool is Tool.CODEX
    assert found.session_id == "c1"
    assert found.cwd == Path("/invented/repo")
    assert found.title == "# Title"
    assert found.summary is None
    assert found.calls == ()
    assert not found.shortened


def test_codex_metadata_of_a_continued_session_is_not_its_own(codex, read):
    other = codex_meta("other", cwd="/invented/other")

    found = codex(other, codex_user("Hi"))
    damaged = read(Tool.CODEX, "{", other, codex_user("Hi"))

    assert (found.session_id, found.cwd) == ("c1", Path("/invented/repo"))
    assert (damaged.session_id, damaged.cwd) == ("c1", None)


def test_codex_new_calls(codex):
    failing = [
        {"type": "input_text", "text": "Script failed"},
        {"type": "input_image", "image_url": "x"},
        {"type": "input_text", "text": "Process exited with code 7"},
    ]
    found = codex(
        _custom("await\n  run()", "t1"),
        _custom("ls", "t2"),
        _custom("sleep 9", "t3"),
        _custom("stopped", "t4", status="incomplete"),
        _output("Exit code: 0\nfine", "t2"),
        _output(failing, "t1"),
        _output("aborted", "t4"),
    )

    error = "Script failed\nProcess exited with code 7"
    assert found.calls == (
        Call("exec", "await run()", True, error, ()),
        Call("exec", "ls", False, "", ()),
        Call("exec", "sleep 9", False, "", ()),
        Call("exec", "stopped", True, "aborted", ()),
    )


@pytest.mark.parametrize(
    ("arguments", "what", "paths"),
    [
        ('{"cmd": "make\\n test", "workdir": "/w"}', "make test", ()),
        ('{"command": ["bash", "-lc", "ls"]}', "bash -lc ls", ()),
        ('{"path": "a.py",\n "n": 1}', '{"path": "a.py", "n": 1}', ("a.py",)),
        ("not\n JSON", "not JSON", ()),
        ("[1]", "[1]", ()),
    ],
)
def test_codex_old_calls(codex, arguments, what, paths):
    output = _output("Exit code: 1", kind="function_call_output")

    found = codex(_function(arguments), output)

    assert found.calls == (Call("shell", what, True, "Exit code: 1", paths),)


def test_codex_local_shell_call(codex):
    action = {"type": "exec", "command": ["ls", "-l"]}
    call = _item("local_shell_call", call_id="t1", status="completed", action=action)

    found = codex(call, _output("exit status 2", kind="function_call_output"))

    assert found.calls == (Call("local_shell", "ls -l", True, "exit status 2", ()),)


@pytest.mark.parametrize(
    ("output", "failed"),
    [
        ("EXITED WITH STATUS: 12", True),
        ("exit code 1", True),
        ("Process exited with code 0", False),
        ("exit codes 1", False),
    ],
)
def test_codex_failure_is_a_code_other_than_0(codex, output, failed):
    assert codex(_custom(), _output(output)).calls[0].failed is failed


@pytest.mark.parametrize(
    "latest",
    [
        {"type": "compacted", "payload": {"message": "New"}},
        _item("compaction", summary="New"),
        _item("context_compacted", message="New"),
    ],
)
def test_codex_latest_compaction_summary_is_no_turn(codex, latest):
    old = {"type": "compacted", "payload": {"message": "Old"}}
    unreadable = _item("compaction", encrypted_content="x")

    found = codex(codex_user("Hi"), old, latest, unreadable)

    assert found.summary == "New"
    assert _texts(found) == ["Hi"]


# Limits of calls


def test_long_commands_and_errors_are_cut(claude, codex):
    what, error = "w " * MAX_WHAT, "exit code 1" + "e" * MAX_ERROR
    expected_what = ("w " * MAX_WHAT)[: MAX_WHAT - 1] + "…"
    expected_error = error[: MAX_ERROR - 1] + "…"

    for found in (
        claude(_use({"command": what}), _result(error, is_error=True)),
        codex(_custom(what), _output(error)),
    ):
        assert found.calls[0].what == expected_what
        assert found.calls[0].error == expected_error
        assert found.shortened


def test_an_answer_that_is_not_kept_shortens_nothing(claude):
    assert not claude(_use({"command": "ls"}), _result("x" * 9999)).shortened


@pytest.mark.parametrize("extra", [0, 3])
def test_the_last_calls_are_kept(claude, codex, extra):
    total = MAX_CALLS + extra
    kept = [str(n) for n in range(extra, total)]

    for found in (
        claude(
            *(_use({"command": str(n)}, f"t{n}") for n in range(total)),
            _result("late", "t0", is_error=True),
        ),
        codex(*(_custom(str(n), f"t{n}") for n in range(total))),
    ):
        assert [call.what for call in found.calls] == kept
        assert found.shortened is bool(extra)
