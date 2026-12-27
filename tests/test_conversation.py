import json
import tracemalloc
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fakes import codex_meta, codex_user, write_records

from cerberus.adapters import conversation_reader
from cerberus.adapters.conversation_reader import ConversationReader
from cerberus.conversation import (
    MAX_ASSISTANT_TEXT,
    MAX_CALLS,
    MAX_CWD,
    MAX_ERROR,
    MAX_ID,
    MAX_LINE,
    MAX_NAME,
    MAX_PATH,
    MAX_PATHS,
    MAX_SUMMARY,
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
from cerberus.redact import ADDRESS, HIDDEN, cut

STAMP = "2026-12-25T10:00:00.500Z"
MARKER = "<!-- cerberus-brief id=0123456789abcdef label=personal -->"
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
        tool, session_id, None, None, (), (), False, 0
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
        found = read(tool, user("abc " * 1001), assistant("abc " * 400))

        assert _texts(found) == ["abc " * 999 + "abc…", "abc " * 374 + "abc…"]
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

    def test_the_goal_and_as_many_others_as_allowed_are_whole(
        self, read, tool, user, assistant
    ):
        others = [assistant(f"turn {n}") for n in range(MAX_TURNS)]

        found = read(tool, user("The goal"), *others)

        assert len(found.turns) == MAX_TURNS + 1
        assert not found.shortened

    def test_the_first_user_turn_and_the_last_ones_stay(
        self, read, tool, user, assistant
    ):
        later = [assistant(f"turn {n}") for n in range(MAX_TURNS + 5)]

        found = read(tool, assistant("Hello"), user("The goal"), *later)

        expected = [f"turn {n}" for n in range(5, MAX_TURNS + 5)]
        assert _texts(found) == ["The goal", *expected]
        assert found.shortened

    @pytest.mark.parametrize("start", ["", "\n "])
    def test_a_brief_that_it_started_from_is_not_typed(
        self, read, tool, user, assistant, start
    ):
        brief = f"{start}{MARKER}\nYou are taking over\n\n# Handoff brief"

        found = read(tool, user(brief), assistant("I will"), user("Go on"))

        assert _texts(found) == ["I will", "Go on"]
        assert found.from_brief and not found.shortened

    def test_the_first_typed_turn_after_a_brief_stays(
        self, read, tool, user, assistant
    ):
        later = [assistant(f"turn {n}") for n in range(MAX_TURNS + 5)]

        found = read(tool, user(MARKER), user("The goal"), *later)

        assert _texts(found)[0] == "The goal" and len(found.turns) == MAX_TURNS + 1

    def test_a_session_of_only_a_brief_has_no_turns(self, read, tool, user, assistant):
        found = read(tool, user(MARKER))

        assert found.turns == () and found.from_brief

    def test_a_brief_that_was_given_later_is_left_out(
        self, read, tool, user, assistant
    ):
        found = read(tool, user("Hi"), user(f"{MARKER}\nx"), user("Go on"))

        assert _texts(found) == ["Hi", "Go on"]
        assert found.shortened and not found.from_brief

    @pytest.mark.parametrize(
        "text", [f"See {MARKER}", f"> {MARKER}", "The cerberus-brief marker"]
    )
    def test_talk_of_a_brief_is_typed(self, read, tool, user, assistant, text):
        found = read(tool, user(text))

        assert _texts(found) == [text] and not found.from_brief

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


def _peak(tool, path):
    """The conversation, and the most memory that reading it took."""
    tracemalloc.start()
    try:
        found = read_conversation(_session(tool, path))
        return found, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def _large_file(path, *records):
    lines = [json.dumps(record) + "\n" for record in records]
    with open(path, "w") as file:
        for _ in range(500):
            file.writelines(lines)
    return path


@pytest.mark.parametrize(
    ("tool", "records"),
    [
        (
            Tool.CLAUDE,
            (
                _user("u" * 100_000),
                _assistant(_text("a" * 10_000)),
                _use({"command": "c" * 10_000}),
                _result("e" * 10_000, is_error=True),
                _use({"command": "never answered"}, call_id="t2"),
            ),
        ),
        (
            Tool.CODEX,
            (
                codex_user("u" * 100_000),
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
    assert path.stat().st_size > 60_000_000

    found, peak = _peak(tool, path)

    assert peak < 8_000_000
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
        ('{"output": "exit code 1", "metadata": {"exit_code": 0}}', False),
        ('{"output": "fine", "metadata": {"exit_code": 3}}', True),
        ('{"exit_code": -9}', True),
        ('{"exit_code": 0, "output": "exit code 1"}', False),
        ('{"exit_code": true}', False),
        ('{"exit_code": "x", "output": "exit code 1"}', True),
        ('Result: {"exit_code": 2}', True),
        ('Result: {"exit_code": 0}', False),
        ('Result: {"exit_code": -9}', True),
        ("1\n2\n3\n4\nexit code 1", True),
        ("1\n2\n3\n4\n5\nexit code 1", False),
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
    what, error = "w " * MAX_WHAT, "exit code 1 " + "e " * MAX_ERROR
    expected_what = ("w " * MAX_WHAT)[: MAX_WHAT - 1] + "…"
    expected_error = cut(error, MAX_ERROR)[0]

    for found in (
        claude(_use({"command": what}), _result(error, is_error=True)),
        codex(_custom(what), _output(error)),
    ):
        assert found.calls[0].what == expected_what
        assert found.calls[0].error == expected_error
        assert found.shortened


def test_an_answer_that_is_not_kept_shortens_nothing(claude):
    assert not claude(_use({"command": "ls"}), _result("x" * 9999)).shortened


def test_a_turn_that_starts_blank_is_kept(claude):
    assert _texts(claude(_user(" \n" * 5000 + "Hi"))) == ["Hi"]


def test_a_turn_of_invisible_characters_only_is_none(claude):
    assert claude(_user("\u200b\x1b[0m")).turns == ()


def test_a_huge_folder_or_id_is_not_used(claude, read):
    huge = "/" + "x" * MAX_CWD
    found = claude(_user("a", cwd=huge), _user("b", cwd=huge[:MAX_CWD]))
    assert found.cwd == Path(huge[:MAX_CWD])
    assert found.shortened

    named = read(Tool.CODEX, codex_meta("i" * (MAX_ID + 1), cwd=huge))
    assert (named.session_id, named.cwd) == ("c1", None)


@pytest.mark.parametrize("extra", [0, 1])
def test_memory_stays_bounded_around_each_limit(tmp_path, extra):
    """Texts as long as are read, and longer by one."""
    records = [
        _user("ü " * 8000 + "x" * extra),
        _assistant(_text("ü " * 3000 + "x" * extra)),
        _use({"command": "ü " * 2000 + "x" * extra}),
        _result("ü " * 2000 + "x" * extra, is_error=True),
    ]
    path = _large_file(tmp_path / "s.jsonl", *records)

    assert _peak(Tool.CLAUDE, path)[1] < 12_000_000


def test_long_texts_that_are_dropped_cost_no_redaction(claude, monkeypatch):
    calls = []
    real = conversation_reader.shorten
    monkeypatch.setattr(
        conversation_reader, "shorten", lambda *a, **k: calls.append(1) or real(*a, **k)
    )

    claude(*(_user("fix the token parser " * 2000) for _ in range(MAX_TURNS * 2)))

    assert len(calls) <= MAX_TURNS + 1  # and the first turn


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


# Redaction, which comes before any cut

SECRET = "sk-ant-" + "aB3dE5fG7h" * 4


@pytest.mark.parametrize("limit", [MAX_ERROR, MAX_WHAT, MAX_USER_TEXT])
def test_a_secret_across_a_limit_is_hidden(claude, codex, limit):
    for offset in range(limit - len(SECRET) - 2, limit + 2):
        text = ("ab " * limit)[: offset - 1] + " " + SECRET + " end" * 9
        for found in (
            claude(_user(text), _use({"command": text}), _result(text, is_error=True)),
            codex(codex_user(text), _custom(text), _output("exit code 1 " + text)),
        ):
            assert "sk-" not in repr(found)


def test_everything_kept_is_redacted_and_counted(claude):
    found = claude(
        _user(f"Mail bob@example.com {SECRET}"),
        _assistant(_text(f"Used {SECRET}")),
        _use({"command": f"run\n{SECRET}", "path": f"/a/{SECRET}"}, name=SECRET),
        _result(f"bad {SECRET}", is_error=True),
        _user(f"Summary {SECRET}", isCompactSummary=True),
    )

    assert _texts(found) == [f"Mail {ADDRESS} {HIDDEN}", f"Used {HIDDEN}"]
    call = Call(HIDDEN, f"run {HIDDEN}", True, f"bad {HIDDEN}", (f"/a/{HIDDEN}",))
    assert found.calls == (call,)
    assert found.summary == f"Summary {HIDDEN}"
    assert found.hidden == 8
    assert not found.shortened


# Sizes of what a transcript can name


def test_huge_names_are_cut(claude, codex):
    name = "tool " * 100_000

    for found in (
        claude(_use({"command": "ls"}, name=name)),
        codex(_function("{}", name=name)),
    ):
        assert found.calls[0].tool == cut(name, MAX_NAME)[0]
        assert len(found.calls[0].tool) <= 100
        assert found.shortened


@pytest.mark.parametrize(("size", "paired"), [(MAX_ID, True), (MAX_ID + 1, False)])
def test_a_huge_id_pairs_nothing(claude, size, paired):
    name = "i" * size

    found = claude(_use({"command": "ls"}, name), _result("no", name, is_error=True))

    assert found.calls[0].failed is paired


def test_the_summary_is_cut(claude, codex):
    text = "word " * 2000

    for found in (
        claude(_user(text, isCompactSummary=True)),
        codex({"type": "compacted", "payload": {"message": text}}),
    ):
        assert found.summary == cut(text, MAX_SUMMARY)[0]
        assert found.shortened


def test_paths_are_cut_and_limited(claude):
    found = claude(_use({"command": "ls", "path": "a b/" * 100}))
    assert found.calls[0].paths == ("a b/" * (MAX_PATH // 4 - 1) + "…",)
    assert found.shortened

    reader = ConversationReader()
    reader.tool = Tool.CLAUDE
    reader.add_call("t1", "Many", "", tuple(str(n) for n in range(MAX_PATHS + 1)))
    many = reader.conversation("s1")
    assert many.calls[0].paths == tuple(str(n) for n in range(MAX_PATHS))
    assert many.shortened


# Pairing


class CountedId(str):
    compared = 0

    def __eq__(self, other):
        CountedId.compared += 1
        return str.__eq__(self, other)

    __hash__ = str.__hash__


def test_a_result_is_not_compared_with_every_call(monkeypatch):
    monkeypatch.setattr(CountedId, "compared", 0)
    reader = ConversationReader()
    for n in range(MAX_CALLS):
        reader.add_call(f"t{n}", "Bash", "ls")

    for n in range(100):
        reader.add_result(CountedId(f"none{n}"), "x", True)

    assert CountedId.compared <= 100


def test_a_reused_id_pairs_with_its_latest_call(claude):
    others = [_use({"command": "x"}, f"t{n}") for n in range(MAX_CALLS - 1)]

    found = claude(
        _use({"command": "first"}, "same"),
        _use({"command": "second"}, "same"),
        *others,
        _result("no", "same", is_error=True),
    )

    assert found.calls[0] == Call("Bash", "second", True, "no", ())


# Damage and interruptions


@pytest.mark.parametrize("tool", [Tool.CLAUDE, Tool.CODEX])
def test_damaged_bytes_and_deep_nesting(tmp_path, tool):
    user = _user("Hi XX") if tool is Tool.CLAUDE else codex_user("Hi XX")
    deep = '{"type": "user", "x": "response_item", "y": ' + "[" * 200_000
    path = write_records(tmp_path / "s.jsonl", deep, user)
    path.write_bytes(path.read_bytes().replace(b"XX", b"\xff\xfe"))

    assert _texts(read_conversation(_session(tool, path))) == ["Hi \ufffd\ufffd"]


def test_an_interrupt_marker_is_no_turn(claude):
    found = claude(
        _user([_text("[Request interrupted by user]")]),
        _user("[Request interrupted by user for tool use]"),
        _user("[Request interrupted by user] Go on"),
    )

    assert _texts(found) == ["[Request interrupted by user] Go on"]
