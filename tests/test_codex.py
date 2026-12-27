import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import codex_meta, codex_user, fake_tool, not_root, write_records

from cerberus.adapters import adapter_for, base, build_env
from cerberus.adapters.codex import CodexAdapter
from cerberus.models import Account, BriefMarker, Label, Tool

WORK = "<!-- cerberus-brief id=b1 label=work -->"
PERSONAL = "<!-- cerberus-brief id=b2 label=personal -->"


def _message(role):
    payload = {"type": "message", "role": role, "content": []}
    return {"type": "response_item", "payload": payload}


@pytest.fixture
def adapter():
    return CodexAdapter()


@pytest.fixture
def codex(home):
    return Account("codex", Tool.CODEX, Label.WORK, home / ".codex")


def _session(account, name, *records, day="2026/12/25", mtime=None):
    path = write_records(account.home / "sessions" / day / f"{name}.jsonl", *records)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_is_registered():
    assert isinstance(adapter_for(Tool.CODEX), CodexAdapter)


def test_default_home_leaves_codex_home_unset(adapter, codex):
    env, removed = build_env(adapter, codex, {"CODEX_HOME": "/x", "A": "1"})

    assert env == {"A": "1"}
    assert removed == ("CODEX_HOME",)


def test_other_home_sets_codex_home(adapter, codex, home):
    other = replace(codex, home=home / ".codex-two")

    assert adapter.env(other) == {"CODEX_HOME": str(home / ".codex-two")}


def test_arguments_and_scrubbed_variables(adapter, codex):
    assert adapter.binary == "codex"
    assert adapter.tool is Tool.CODEX
    assert adapter.login_args() == ("login",)
    assert adapter.resume_args("abc") == ("resume", "abc")
    assert set(adapter.scrub) == {
        "CODEX_HOME",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "OPENAI_BASE_URL",
        "CODEX_ACCESS_TOKEN",
    }


@pytest.mark.parametrize(("code", "expected"), [(0, True), (1, False)])
def test_signed_in_follows_login_status(
    adapter, codex, home, monkeypatch, code, expected
):
    fake_tool(home, "codex", f"sys.exit({code})")
    monkeypatch.setenv("PATH", str(home / "bin"))
    monkeypatch.setenv("OPENAI_API_KEY", "invented")

    assert adapter.signed_in(codex) is expected

    call = json.loads((home / "codex.json").read_text())
    assert call["args"] == ["login", "status"]
    assert "OPENAI_API_KEY" not in call["env"]


def test_reads_a_session(adapter, codex):
    path = _session(
        codex,
        "rollout-1",
        codex_meta("c1", source="cli", instructions="x" * 30_000),
        codex_user("Fix the\n  parser"),
        codex_user("second"),
        mtime=2000,
    )

    session = adapter.read_session(path)

    assert session.id == "c1"
    assert session.tool is Tool.CODEX
    assert session.path == path
    assert session.cwd == Path("/invented/repo")
    assert session.title == "Fix the parser"
    assert session.updated == 2000
    assert session.size == path.stat().st_size
    assert session.owners == ("acct-a",)
    assert session.markers == ()


def test_title_is_at_most_80_characters(adapter, codex):
    path = _session(codex, "s", codex_meta(), codex_user("word\n" * 40))

    assert adapter.read_session(path).title == "word " * 16


def test_exec_sessions_are_skipped(adapter, codex):
    path = _session(codex, "s", codex_meta(source="exec"), codex_user("Hi"))

    assert adapter.read_session(path) is None


@pytest.mark.parametrize("source", [3, ["exec"], {"subagent": {"x": 1}}])
def test_sessions_of_sub_agents_are_skipped(adapter, codex, source):
    path = _session(codex, "s", codex_meta(source=source), codex_user("Hi"))

    assert adapter.read_session(path) is None
    assert adapter.is_untyped(path)


@pytest.mark.parametrize("source", [None, "cli", "vscode"])
def test_other_kinds_of_source_are_accepted(adapter, codex, source):
    path = _session(codex, "s", codex_meta(source=source), codex_user("Hi"))

    assert adapter.read_session(path).title == "Hi"


def test_only_typed_items_count_when_kinds_are_given(adapter, codex):
    injected = codex_user("Injected", "Plain", kinds=["agents_md", "environment"])
    mixed = codex_user("Injected", "<b>typed</b>", "extra", kinds=["x", "user.text"])
    path = _session(codex, "s", codex_meta(), injected, mixed)

    assert adapter.read_session(path).title == "<b>typed</b>"


def test_injected_items_are_dropped_without_kinds(adapter, codex):
    path = _session(
        codex,
        "s",
        codex_meta(),
        codex_user("# AGENTS.md instructions for /repo", "<environment_context>"),
        codex_user("  <x>", "Real question"),
    )

    assert adapter.read_session(path).title == "Real question"


@pytest.mark.parametrize("kinds", [None, ["user.text"]])
def test_brief_marker_is_typed_text(adapter, codex, kinds):
    message = codex_user(f"{PERSONAL}\nGo on", kinds=kinds)
    session = adapter.read_session(_session(codex, "s", codex_meta(), message))

    assert session.markers == (BriefMarker("b2", Label.PERSONAL, True),)
    assert session.title == "Go on"


def test_an_injected_marker_is_read_beside_a_typed_one(adapter, codex):
    path = _session(
        codex,
        "s",
        codex_meta(),
        codex_user(f"# AGENTS.md\n{WORK}", kinds=["agents_md"]),
        codex_user(PERSONAL, kinds=["user.text"]),
    )

    assert adapter.read_session(path).markers == (
        BriefMarker("b1", Label.WORK, False),
        BriefMarker("b2", Label.PERSONAL, True),
    )


def test_an_injected_personal_marker_is_not_leading(adapter, codex):
    message = codex_user(PERSONAL, "Hi", kinds=["other", "user.text"])
    path = _session(codex, "s", codex_meta(), message)

    expected = (BriefMarker("b2", Label.PERSONAL, False),)
    assert adapter.read_session(path).markers == expected


def test_marker_after_the_first_message_does_not_count(adapter, codex):
    path = _session(codex, "s", codex_meta(), codex_user("Hi"), codex_user(WORK))

    assert adapter.read_session(path).markers == ()


def test_empty_title_falls_back_to_the_session_id(adapter, codex):
    path = _session(codex, "s", codex_meta("c9"), codex_user(WORK))

    assert adapter.read_session(path).title == "c9"


def test_owners_of_copied_history_are_kept(adapter, codex):
    path = _session(
        codex,
        "s",
        codex_meta("c1", owner="acct-a"),
        codex_meta("parent", cwd="/other", owner="acct-b"),
        codex_user("Hi"),
        codex_meta("parent", owner="acct-c"),
    )

    session = adapter.read_session(path)

    assert (session.id, session.cwd) == ("c1", Path("/invented/repo"))
    assert session.owners == ("acct-a", "acct-b", "acct-c")


def test_skips_unknown_and_truncated_records(adapter, codex):
    path = _session(
        codex,
        "s",
        codex_meta(cwd=7, owner=3),
        {"type": "something-new", "payload": {"role": "user"}},
        'not json "user"',
        '["user"]',
        {"type": "session_meta", "payload": "wrong"},
        {"type": "response_item", "payload": "user"},
        {"type": "response_item", "payload": {"type": "message", "role": "user"}},
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [None, "x", {"text": 5}],
                "internal_chat_message_metadata_passthrough": "wrong",
            },
        },
        {
            "type": "response_item",
            "payload": {"type": "message", "role": "assistant", "content": "user"},
        },
        codex_user("Hello there"),
        '{"type":"response_item","payload":{"role":"user","content":"cut',
    )

    session = adapter.read_session(path)

    assert session.title == "Hello there"
    assert (session.cwd, session.owners) == (None, ("",))


@pytest.mark.parametrize(
    "records",
    [
        (),
        (codex_meta(),),
        (codex_meta(), codex_user("<environment_context>")),
    ],
)
def test_no_session_without_user_text(adapter, codex, records):
    assert adapter.read_session(_session(codex, "s", *records)) is None


ROLLOUT = "rollout-2026-12-25T10-00-00-"


@pytest.mark.parametrize(
    "first",
    [
        '{"type":"session_meta","payload":{"id":"cut',
        '{"ty',
        {"type": "session_meta", "payload": "wrong"},
        codex_meta(session_id=None, owner=None),
    ],
)
def test_damaged_first_record_leaves_an_unidentified_owner(adapter, codex, first):
    message = codex_user(PERSONAL)
    path = _session(codex, f"{ROLLOUT}0199-ab", first, message)

    session = adapter.read_session(path)

    assert (session.id, session.owners) == ("0199-ab", ("",))


def test_session_without_any_metadata_is_listed(adapter, codex):
    session = adapter.read_session(_session(codex, "odd", codex_user("Hi")))

    assert (session.id, session.title, session.owners) == ("odd", "Hi", ("",))


@pytest.mark.parametrize(
    ("own", "parent", "expected"),
    [
        (codex_meta(owner=None), codex_meta(owner="acct-p"), ("", "acct-p")),
        (codex_meta(owner="acct-p"), codex_meta(owner=None), ("acct-p", "")),
        (codex_meta(), '{"type":"session_meta","payload":{"id', ("acct-a", "")),
    ],
)
def test_owner_record_that_names_nobody_is_kept(adapter, codex, own, parent, expected):
    path = _session(codex, "s", own, parent, codex_user("Hi"))

    assert adapter.read_session(path).owners == expected


def test_unparsable_user_line_counts_until_something_is_typed(adapter, codex):
    cut = json.dumps(codex_user(WORK))[:-5]
    before = _session(codex, "before", codex_meta(), cut, codex_user(PERSONAL))
    after = _session(codex, "after", codex_meta(), codex_user(PERSONAL), cut)

    assert adapter.read_session(before).owners == ("acct-a", "")
    assert adapter.read_session(after).owners == ("acct-a",)


def test_unreadable_file_is_an_error(adapter, tmp_path):
    for path in (tmp_path / "gone.jsonl", tmp_path):
        with pytest.raises(OSError):
            adapter.read_session(path)


def test_irrelevant_lines_are_not_parsed(adapter, codex, monkeypatch):
    path = _session(
        codex,
        "s",
        codex_meta(),
        {"type": "event_msg", "payload": {}},
        codex_user("Hi"),
        codex_user("later"),
        {"type": "event_msg", "payload": 'quoted "session_meta"'},
    )
    parsed = []
    real = json.loads
    monkeypatch.setattr(base.json, "loads", lambda x: parsed.append(x) or real(x))

    adapter.read_session(path)

    assert len({bytes(line) for line in parsed}) == 2


def test_sessions_of_one_folder_or_all(adapter, codex, home):
    repo = home / "repo"
    repo.mkdir()
    (home / "link").symlink_to(repo)
    one = _session(codex, "one", codex_meta(cwd=str(repo)))
    two = _session(codex, "two", codex_meta(cwd=str(home / "link")), day="2025/01/02")
    three = _session(codex, "three", codex_meta(cwd="/elsewhere"))
    bad = _session(codex, "bad", "{cut", codex_meta(cwd=str(repo)))
    null = _session(codex, "null", codex_meta(cwd="/a\0b"))
    write_records(codex.home / "sessions" / "2026" / "stray.jsonl", codex_meta())
    write_records(codex.home / "sessions/2026/12/25/notes.txt", codex_meta())

    assert set(adapter.sessions(codex, None)) == {one, two, three, bad, null}
    assert set(adapter.sessions(codex, repo)) == {one, two}
    assert set(adapter.sessions(codex, home / "link")) == {one, two}


def test_no_sessions_folder_is_empty(adapter, codex):
    assert list(adapter.sessions(codex, None)) == []


@not_root
@pytest.mark.parametrize("folder", ["sessions", "sessions/2026/12", "sessions/2026"])
def test_unlistable_folder_is_not_taken_as_empty(adapter, codex, locked, folder):
    _session(codex, "s", codex_meta())
    locked(codex.home / folder)

    with pytest.raises(OSError):
        list(adapter.sessions(codex, None))


def test_files_that_vanish_are_passed_over(adapter, codex, home):
    kept = _session(codex, "kept", codex_meta(cwd=str(home), owner="acct-b"))
    kept.with_name("gone.jsonl").symlink_to(home / "nowhere")

    assert list(adapter.sessions(codex, home)) == [kept]


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        ([codex_meta()], True),
        ([codex_meta(source="exec"), {"kind": "new"}], True),
        ([codex_meta(), codex_user("<environment_context>x")], True),
        ([codex_meta(), _message("developer")], True),
        ([codex_meta(), _message("assistant")], False),
        ([{"kind": "new"}], False),
    ],
)
def test_untyped_is_told_from_unknown(home, records, expected):
    path = write_records(home / "a.jsonl", *records)

    assert CodexAdapter().read_session(path) is None
    assert CodexAdapter().is_untyped(path) is expected
