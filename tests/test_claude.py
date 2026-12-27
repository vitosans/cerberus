import builtins
import io
import json
import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import assert_stops, fake_tool, not_root, read_pids, sleeping_claude
from fakes import write_records as _write

from cerberus.adapters import adapter_for, base, build_env, claude
from cerberus.adapters.base import BRIEF_MARKER
from cerberus.adapters.claude import (
    ClaudeAdapter,
    project_dir_name,
    prompt_history,
    running,
    state_file,
)
from cerberus.models import Account, BriefMarker, Label, Tool

DATA = Path(__file__).parent / "data" / "claude"
STAT = Path("/proc/self/stat")
needs_proc = pytest.mark.skipif(not STAT.exists(), reason="no /proc")


@pytest.fixture
def adapter():
    return ClaudeAdapter()


@pytest.fixture
def personal(home):
    return Account("claude", Tool.CLAUDE, Label.PERSONAL, home / ".claude")


def _user(content, **extra):
    return {"type": "user", "message": {"role": "user", "content": content}, **extra}


def test_is_registered():
    assert isinstance(adapter_for(Tool.CLAUDE), ClaudeAdapter)


def test_personal_leaves_config_dir_unset(adapter, personal, home):
    env, removed = build_env(adapter, personal, {"CLAUDE_CONFIG_DIR": "/x", "A": "1"})

    assert env == {"A": "1"}
    assert removed == ("CLAUDE_CONFIG_DIR",)
    assert state_file(personal) == home / ".claude.json"


def test_work_sets_config_dir(adapter, account, home):
    assert adapter.env(account) == {"CLAUDE_CONFIG_DIR": str(home / ".claude-work")}
    assert state_file(account) == home / ".claude-work" / ".claude.json"


def test_scrubs_every_login_override(adapter):
    assert set(adapter.scrub) == {
        "CLAUDE_CONFIG_DIR",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_PROFILE",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDECODE",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_CODE_CHILD_SESSION",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
        "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR",
        "CLAUDE_CODE_SESSION_ACCESS_TOKEN",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        "ANTHROPIC_CONFIG_DIR",
        "ANTHROPIC_IDENTITY_TOKEN",
        "ANTHROPIC_IDENTITY_TOKEN_FILE",
        "ANTHROPIC_CUSTOM_HEADERS",
        "ANTHROPIC_UNIX_SOCKET",
        "CLAUDE_CODE_USE_GATEWAY",
        "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    }


def test_login_and_resume_args(adapter, account):
    assert adapter.binary == "claude"
    assert adapter.tool is Tool.CLAUDE
    assert adapter.login_args() == ("auth", "login")
    assert adapter.resume_args("abc") == ("--resume", "abc")


def test_identity_is_read_again_on_every_call(adapter, account):
    path = state_file(account)
    _write(path, {"oauthAccount": {"accountUuid": "acct-a"}})
    assert adapter.identity(account) == "acct-a"

    _write(path, {"oauthAccount": {"accountUuid": "acct-b"}})
    assert adapter.identity(account) == "acct-b"


@pytest.mark.parametrize("content", [None, "{}", '{"other": 1}'])
def test_identity_is_none_when_signed_out(adapter, account, content):
    if content is not None:
        _write(state_file(account), content)

    assert adapter.identity(account) is None


@pytest.mark.parametrize(
    "content",
    [
        "",
        "{",
        "[]",
        '{"oauthAccount": null}',
        '{"oauthAccount": 3}',
        '{"oauthAccount": {}}',
        '{"oauthAccount": {"accountUuid": 5}}',
        '{"oauthAccount": {"accountUuid": ""}}',
    ],
)
def test_identity_that_cannot_be_told_is_empty(adapter, account, content):
    _write(state_file(account), content)

    assert adapter.identity(account) == ""


def test_identity_is_empty_if_the_state_file_is_unreadable(adapter, account):
    state_file(account).mkdir(parents=True)

    assert adapter.identity(account) == ""


@pytest.mark.parametrize(("code", "expected"), [(0, True), (1, False)])
def test_signed_in_follows_auth_status(
    adapter, account, home, monkeypatch, code, expected
):
    fake_tool(home, "claude", f"sys.exit({code})")
    monkeypatch.setenv("PATH", str(home / "bin"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "invented")

    assert adapter.signed_in(account) is expected

    call = json.loads((home / "claude.json").read_text())
    assert call["args"] == ["auth", "status"]
    assert call["env"]["CLAUDE_CONFIG_DIR"] == str(account.home)
    assert "ANTHROPIC_API_KEY" not in call["env"]


def test_signed_in_is_false_without_the_program(adapter, account, home, monkeypatch):
    monkeypatch.setenv("PATH", str(home / "nowhere"))

    assert adapter.signed_in(account) is False


def test_signed_in_is_false_on_timeout(adapter, account, home, monkeypatch):
    monkeypatch.setattr(base, "_SIGNED_IN_TIMEOUT", 1)
    pids = sleeping_claude(home)
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{os.environ['PATH']}")

    assert adapter.signed_in(account) is False
    assert_stops(*read_pids(pids))


@pytest.mark.parametrize(
    ("folder", "name"),
    [
        ("/a/b_c.d", "-a-b-c-d"),
        ("/é/漢", "----"),
        ("/a\N{ROCKET}b", "-a--b"),  # two units to JavaScript
    ],
)
def test_project_dir_name(folder, name):
    assert project_dir_name(Path(folder)) == name


def test_sessions_of_one_folder_or_all(adapter, account):
    projects = account.home / "projects"
    one = _write(projects / "-a-b" / "s1.jsonl", _user("hi"))
    two = _write(projects / "-c" / "s2.jsonl", _user("hi"))
    _write(projects / "-a-b" / "s1" / "deeper.jsonl", _user("hi"))
    _write(projects / "-a-b" / "notes.txt", "x")

    assert list(adapter.sessions(account, Path("/a/b"))) == [one]
    assert sorted(adapter.sessions(account, None)) == [one, two]
    assert list(adapter.sessions(account, Path("/missing"))) == []
    assert list(adapter.sessions(replace(account, home=Path("/no")), None)) == []


def test_reads_owners_title_cwd(adapter, tmp_path):
    path = Path(shutil.copy(DATA / "two_owners.jsonl", tmp_path / "abc.jsonl"))
    os.utime(path, (1000, 2000))

    session = adapter.read_session(path)

    assert session.id == "abc"
    assert session.tool is Tool.CLAUDE
    assert session.path == path
    assert session.cwd == Path("/invented/repo")
    assert session.owners == ("acct-b", "acct-a")
    assert session.title == "Parser fix"
    assert session.updated == 2000
    assert session.size == path.stat().st_size
    assert session.markers == ()


def test_skips_unknown_and_truncated_records(adapter):
    session = adapter.read_session(DATA / "truncated.jsonl")

    assert session.title == "Hello there"
    assert session.cwd == Path("/invented/repo")
    assert session.owners == ("",)


def test_skips_bytes_that_are_not_text_and_deep_nesting(adapter, tmp_path):
    path = tmp_path / "s.jsonl"
    deep = b'{"type":"user","x":' + b"[" * 100_000 + b"]" * 100_000 + b"}\n"
    path.write_bytes(
        b'{"type":"user","x":"\xff"}\n' + deep + json.dumps(_user("ok")).encode()
    )

    assert adapter.read_session(path).title == "ok"


def test_no_user_messages_returns_none(adapter):
    assert adapter.read_session(DATA / "no_user_text.jsonl") is None


def test_unreadable_file_is_an_error(adapter, tmp_path):
    for path in (tmp_path / "gone.jsonl", tmp_path):
        with pytest.raises(OSError):
            adapter.read_session(path)


@pytest.mark.parametrize(
    "record",
    [
        {"type": "session-owner"},
        {"type": "session-owner", "accountUuid": ""},
        {"type": "session-owner", "accountUuid": 5},
        '{"type":"session-owner","accountUu',
        '{"type":"session-owner","accountUuid":"acct-b"}{"type":"session-owner"}',
    ],
)
def test_owner_record_that_names_nobody_is_kept(adapter, tmp_path, record):
    known = {"type": "session-owner", "accountUuid": "acct-a"}
    path = _write(tmp_path / "s.jsonl", known, _user("Hi"), record)

    assert adapter.read_session(path).owners == ("acct-a", "")


def _derived(*sessions, own="s"):
    return {"type": "derived-from", "v": 1, "sessionId": own, "sessions": sessions}


def test_parents_are_unique_in_order_and_without_itself(adapter, tmp_path):
    path = _write(
        tmp_path / "s.jsonl",
        _derived({"id": "b", "via": "subprocess"}, {"id": "s", "via": "compact"}),
        _user("Hi"),
        _derived({"id": "a", "via": "fork", "started": "2026"}, {"id": "b"}),
        _derived({"id": "c", "via": "never seen"}),
        _derived(),
    )
    session = adapter.read_session(path)

    assert session.parents == ("b", "a", "c")
    assert session.owners == ()


@pytest.mark.parametrize(
    "record",
    [
        {"type": "derived-from"},
        {"type": "derived-from", "sessions": {"id": "b"}},
        _derived("b"),
        _derived({"via": "fork"}),
        _derived({"id": ""}),
        _derived({"id": 5}),
        '{"type":"derived-from","v":1,"sess',
    ],
)
def test_a_damaged_parent_record_is_an_unknown_owner(adapter, tmp_path, record):
    good = _derived({"id": "a"})
    path = _write(tmp_path / "s.jsonl", _user("Hi"), good, record)
    session = adapter.read_session(path)

    assert (session.owners, session.parents) == (("",), ("a",))


def test_the_good_part_of_a_damaged_parent_record_counts(adapter, tmp_path):
    path = _write(tmp_path / "s.jsonl", _user("Hi"), _derived({}, {"id": "a"}))
    session = adapter.read_session(path)

    assert (session.owners, session.parents) == (("",), ("a",))


def test_a_parent_record_is_a_known_one(adapter, tmp_path):
    path = _write(tmp_path / "s.jsonl", _derived({"id": "a"}))

    assert adapter.read_session(path) is None
    assert adapter.is_untyped(path)


def test_unparsable_user_line_counts_until_something_is_typed(adapter, tmp_path):
    cut = json.dumps(_user(WORK))[:-5]
    before = _write(tmp_path / "before.jsonl", cut, _user(PERSONAL))
    after = _write(tmp_path / "after.jsonl", _user(PERSONAL), cut)

    assert adapter.read_session(before).owners == ("",)
    assert adapter.read_session(after).owners == ()


def test_unparsable_title_or_folder_line_is_no_evidence(adapter, tmp_path):
    path = _write(
        tmp_path / "s.jsonl",
        '{"type":"ai-title","aiTitle":"cut',
        '{"type":"assistant","cwd":"/cut',
        _user("Hi"),
    )

    assert adapter.read_session(path).owners == ()


def test_title_falls_back_to_first_user_text(adapter, tmp_path):
    path = _write(tmp_path / "s.jsonl", _user("word\n" * 40), _user("second"))

    title = adapter.read_session(path).title

    assert title == ("word " * 16)
    assert len(title) == 80


def test_injected_block_does_not_hide_the_prompt(adapter, tmp_path):
    blocks = [
        {"type": "text", "text": "<ide_opened_file>x</ide_opened_file>"},
        {"type": "text", "text": "Real question"},
    ]
    path = _write(tmp_path / "s.jsonl", _user(blocks))

    assert adapter.read_session(path).title == "Real question"


def test_marked_message_is_a_user_message(adapter):
    session = adapter.read_session(DATA / "marked.jsonl")

    assert session.markers == (BriefMarker("b1", Label.WORK, True),)
    assert session.title == "Continue the refactor of the store"


@pytest.mark.parametrize("label", ["work", "personal", "unknown"])
def test_marker_labels(adapter, tmp_path, label):
    marker = f"<!-- cerberus-brief id=x-1 label={label} -->"
    path = _write(tmp_path / "s.jsonl", _user(f"  {marker}\nGo on"))

    assert BRIEF_MARKER.search(marker)
    expected = (BriefMarker("x-1", Label(label), True),)
    assert adapter.read_session(path).markers == expected


def test_marker_only_in_first_user_message(adapter):
    session = adapter.read_session(DATA / "late_marker.jsonl")

    assert session.markers == ()
    assert session.title == "Start here"


def test_irrelevant_lines_are_not_parsed(adapter, tmp_path, monkeypatch):
    assistant = {"type": "assistant", "userType": "external", "cwd": "/invented"}
    path = _write(
        tmp_path / "s.jsonl",
        {"type": "progress", "data": "before"},
        _user("first", cwd="/invented"),
        assistant,
        _user("later", cwd="/invented"),
        {"type": "progress", "data": 'quoted "session-owner" text'},
        {"type": "session-owner", "accountUuid": "acct-a"},
        {"type": "ai-title", "aiTitle": "Done"},
    )
    parsed = []
    real = json.loads

    def counting(line, *args, **kwargs):
        parsed.append(line)
        return real(line, *args, **kwargs)

    monkeypatch.setattr(base.json, "loads", counting)

    session = adapter.read_session(path)

    assert len(parsed) == 3
    assert (session.title, session.owners) == ("Done", ("acct-a",))


def test_finds_cwd_after_the_first_user_text(adapter, tmp_path):
    path = _write(
        tmp_path / "s.jsonl",
        _user("first"),
        {"type": "assistant", "cwd": "/invented/late"},
    )

    assert adapter.read_session(path).cwd == Path("/invented/late")


def test_prompt_history_names_sessions_and_when(account):
    account.home.mkdir()
    assert prompt_history(account) == {}

    _write(
        account.home / "history.jsonl",
        {"display": "a", "sessionId": "s1", "timestamp": 1700000000123},
        {"display": "b", "sessionId": "s2", "timestamp": "today"},
        {"display": "c", "sessionId": "s1"},
        {"display": "d", "sessionId": 4},
        {"display": "e"},
        '["sessionId"]',
        '{"sessionId": "cut',
    )

    assert prompt_history(account) == {
        "s1": {1700000000123, None},
        "s2": {None},
        "cut": {None},
    }


@pytest.mark.parametrize(
    "line",
    [
        '{"display":"a","sessionId":"s1"}{"display":"b","sessionId": "s2"}',
        '{"display":"a","sessionId":"s1{"display":"b","sessionId":"s2"}',
        '{"sessionId":"s1","display":"cut {"display":"b","sessionId":"s2"}',
    ],
)
def test_run_together_history_lines_hide_no_id(account, line):
    _write(account.home / "history.jsonl", line)

    assert prompt_history(account).keys() == {"s1", "s2"}


def test_quoted_history_text_is_not_an_id(account):
    text = json.dumps({"sessionId": "quoted"})
    line = json.dumps({"display": text, "sessionId": "s1"})
    _write(account.home / "history.jsonl", f"{line}{line}")

    assert prompt_history(account).keys() == {"s1"}


@pytest.mark.parametrize("how", ["folder", "dangling", "no home", "dangling home"])
def test_unreadable_prompt_history_is_not_taken_as_empty(account, how):
    history = account.home / "history.jsonl"
    if how == "folder":
        history.mkdir(parents=True)
    elif how == "dangling":
        account.home.mkdir()
        history.symlink_to("gone")
    elif how == "dangling home":
        account.home.symlink_to("gone")

    with pytest.raises(OSError):
        prompt_history(account)


def test_running_ignores_dead_pids(account):
    done = subprocess.Popen(["/bin/true"])
    done.wait()
    sessions = account.home / "sessions"
    _write(sessions / f"{os.getpid()}.json", {})
    _write(sessions / f"{done.pid}.json", {})
    _write(sessions / f"{os.getppid()}.key", "x")
    for name in ("0.json", "-1.json", "notes.json", f"{10**30}.json"):
        _write(sessions / name, {})

    assert running(account) == [os.getpid()]


def test_running_counts_a_process_of_another_user(account, monkeypatch):
    def denied(pid, signal):
        raise PermissionError

    _write(account.home / "sessions" / "123.json", {})
    monkeypatch.setattr(claude.os, "kill", denied)

    assert running(account) == [123]


def test_running_without_a_sessions_folder(account):
    assert running(account) == []


def test_never_opens_credentials(adapter, account, home, monkeypatch):
    credentials = _write(account.home / ".credentials.json", "{}")
    credentials.chmod(0)
    session = _write(account.home / "projects" / "-a" / "s.jsonl", _user("hi"))
    _write(account.home / "history.jsonl", {"sessionId": "s"})
    _write(account.home / "sessions" / f"{os.getpid()}.json", {})
    _write(state_file(account), {"oauthAccount": {"accountUuid": "acct-a"}})
    fake_tool(home, "claude")
    monkeypatch.setenv("PATH", str(home / "bin"))
    opened = []
    real = io.open

    def recording(file, *args, **kwargs):
        opened.append(str(file))
        return real(file, *args, **kwargs)

    monkeypatch.setattr(io, "open", recording)
    monkeypatch.setattr(builtins, "open", recording)

    assert adapter.identity(account) == "acct-a"
    assert adapter.signed_in(account)
    assert list(adapter.sessions(account, None)) == [session]
    assert adapter.read_session(session).title == "hi"
    assert prompt_history(account).keys() == {"s"}
    assert running(account) == [os.getpid()]
    assert opened
    assert str(credentials) not in opened


def _start_time():
    return STAT.read_bytes().rpartition(b")")[2].split()[19].decode()


@needs_proc
@pytest.mark.parametrize("as_type", [str, int])
def test_running_counts_a_pid_with_its_start_time(account, as_type):
    entry = {"procStart": as_type(_start_time())}
    _write(account.home / "sessions" / f"{os.getpid()}.json", entry)

    assert running(account) == [os.getpid()]


@needs_proc
def test_running_ignores_a_recycled_pid(account):
    entry = {"procStart": str(int(_start_time()) + 1)}
    _write(account.home / "sessions" / f"{os.getpid()}.json", entry)

    assert running(account) == []


@pytest.mark.parametrize("content", [None, b"x (a) b) " + b"1 " * 5])
def test_running_takes_a_live_pid_without_a_usable_proc(
    account, tmp_path, monkeypatch, content
):
    if content is not None:
        stat = tmp_path / "proc" / str(os.getpid()) / "stat"
        stat.parent.mkdir(parents=True)
        stat.write_bytes(content)
    monkeypatch.setattr(claude, "_PROC", tmp_path / "proc")
    _write(account.home / "sessions" / f"{os.getpid()}.json", {"procStart": "5"})

    assert running(account) == [os.getpid()]


def test_running_parses_a_process_name_with_parentheses(account, tmp_path, monkeypatch):
    stat = tmp_path / "proc" / str(os.getpid()) / "stat"
    stat.parent.mkdir(parents=True)
    fields = " ".join(str(number) for number in range(3, 30))
    stat.write_text(f"{os.getpid()} (a) (b c) {fields}\n")
    monkeypatch.setattr(claude, "_PROC", tmp_path / "proc")
    entry = account.home / "sessions" / f"{os.getpid()}.json"

    _write(entry, {"procStart": "22"})
    assert running(account) == [os.getpid()]

    _write(entry, {"procStart": "21"})
    assert running(account) == []


@pytest.mark.parametrize("content", ["{cut", "[]", '{"procStart": []}'])
def test_running_counts_a_live_pid_with_an_unparsable_entry(account, content):
    _write(account.home / "sessions" / f"{os.getpid()}.json", content)

    assert running(account) == [os.getpid()]


@not_root
def test_running_counts_a_live_pid_with_an_unreadable_entry(account, locked):
    done = subprocess.Popen(["/bin/true"])
    done.wait()
    for pid in (os.getpid(), done.pid):
        locked(_write(account.home / "sessions" / f"{pid}.json", {}))

    assert running(account) == [os.getpid()]


@not_root
def test_unlistable_sessions_folder_is_not_taken_as_empty(account, locked):
    _write(account.home / "sessions" / "1.json", {})
    locked(account.home / "sessions")

    with pytest.raises(OSError):
        running(account)


@not_root
@pytest.mark.parametrize(
    ("folder", "cwd"),
    [
        ("projects", None),
        ("projects", Path("/a")),
        ("projects/-a", None),
        ("projects/-a", Path("/a")),
    ],
)
def test_unlistable_project_folder_is_not_taken_as_empty(
    adapter, account, locked, folder, cwd
):
    _write(account.home / "projects" / "-a" / "s.jsonl", _user("hi"))
    locked(account.home / folder)

    with pytest.raises(OSError):
        list(adapter.sessions(account, cwd))


def test_stray_file_in_projects_is_skipped(adapter, account):
    _write(account.home / "projects" / "stray", "x")

    assert list(adapter.sessions(account, None)) == []


def test_ai_title_is_one_line_of_80_characters(adapter, tmp_path):
    title = {"type": "ai-title", "aiTitle": "word\n" * 40}
    path = _write(tmp_path / "s.jsonl", _user("hi"), title)

    assert adapter.read_session(path).title == "word " * 16


def test_empty_title_falls_back_to_the_session_id(adapter, tmp_path):
    marker = "<!-- cerberus-brief id=b1 label=work -->"
    path = _write(tmp_path / "abc-123.jsonl", _user(marker))

    assert adapter.read_session(path).title == "abc-123"


def test_a_quoted_personal_marker_is_not_leading(adapter, tmp_path):
    marker = "<!-- cerberus-brief id=b1 label=personal -->"
    path = _write(tmp_path / "s.jsonl", _user(f"Why is this here?\n{marker}"))

    expected = (BriefMarker("b1", Label.PERSONAL, False),)
    assert adapter.read_session(path).markers == expected


WORK = "<!-- cerberus-brief id=b1 label=work -->"
PERSONAL = "<!-- cerberus-brief id=b2 label=personal -->"
UNKNOWN = "<!-- cerberus-brief id=b3 label=unknown -->"


@pytest.mark.parametrize(
    ("before", "typed", "expected"),
    [
        (_user(f"<div>\n{WORK}"), PERSONAL, [("b1", False), ("b2", True)]),
        (_user(WORK, isMeta=True), PERSONAL, [("b1", False), ("b2", True)]),
        (_user([{"type": "tool_result", "content": WORK}]), "Hi", [("b1", False)]),
        (_user(f"<div>\n{UNKNOWN}"), WORK, [("b3", False), ("b1", True)]),
        (_user(PERSONAL, isMeta=True), "Hi", [("b2", False)]),
        (_user(PERSONAL, isMeta=True), PERSONAL, [("b2", True)]),
        (_user("<div>"), "Hi", []),
    ],
)
def test_markers_before_the_first_typed_message(
    adapter, tmp_path, before, typed, expected
):
    path = _write(tmp_path / "s.jsonl", before, _user(f"{typed}\nGo on"))

    found = adapter.read_session(path).markers
    assert [(marker.brief_id, marker.is_leading) for marker in found] == expected
