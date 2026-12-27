import errno
import json
import os
import sqlite3
import stat
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fakes import (
    AGY_TIME,
    agy_database,
    agy_transcript,
    fake_tool,
    not_root,
    write_records,
)
from migration import tree_hash

from cerberus.adapters import adapter_for, agy, build_env
from cerberus.adapters.agy import AgyAdapter
from cerberus.models import Account, Label, Tool

WORK = "<!-- cerberus-brief id=b1 label=work -->"
PERSONAL = "<!-- cerberus-brief id=b2 label=personal -->"
SECONDS = datetime(2026, 12, 25, 23, 3, 43, 942848, tzinfo=UTC).timestamp()


@pytest.fixture
def adapter():
    return AgyAdapter()


@pytest.fixture
def account(home):
    folder = home / ".gemini" / "antigravity-cli"
    return Account("agy", Tool.AGY, Label.PERSONAL, folder)


def _row(conversation="a1", title="Title", time=AGY_TIME, uris='["file:///r"]'):
    return (conversation, title, time, uris)


def test_is_registered():
    assert isinstance(adapter_for(Tool.AGY), AgyAdapter)


def test_arguments_and_scrubbed_variables(adapter, account):
    env, removed = build_env(
        adapter, account, {"GEMINI_API_KEY": "x", "GOOGLE_API_KEY": "y", "A": "1"}
    )

    assert (env, set(removed)) == ({"A": "1"}, {"GEMINI_API_KEY", "GOOGLE_API_KEY"})
    assert (adapter.binary, adapter.tool) == ("agy", Tool.AGY)
    assert adapter.login_args() == ("login",)
    assert adapter.resume_args("abc") == ("--conversation", "abc")
    assert adapter.identity(account) is None


@pytest.mark.parametrize(("code", "expected"), [(0, True), (1, False)])
def test_signed_in_follows_login_status(
    adapter, account, home, monkeypatch, code, expected
):
    fake_tool(home, "agy", f"sys.exit({code})")
    monkeypatch.setenv("PATH", str(home / "bin"))

    assert adapter.signed_in(account) is expected
    assert json.loads((home / "agy.json").read_text())["args"] == ["login", "--status"]


def test_reads_a_session(adapter, account):
    agy_database(account.home, _row(title="Parser\n fix", uris='["file:///r%20x"]'))
    path = agy_transcript(
        account.home, "a1", "<USER_REQUEST>Hi</USER_REQUEST><META>x</META>"
    )

    assert list(adapter.sessions(account, None)) == [path]
    session = adapter.read_session(path)

    assert session.id == "a1"
    assert session.tool is Tool.AGY
    assert session.path == path
    assert session.cwd == Path("/r x")
    assert session.title == "Parser fix"
    assert session.updated == SECONDS
    assert session.size == path.stat().st_size
    assert (session.owners, session.marker) == ((), None)
    assert session.marker_id is None


@pytest.mark.parametrize("title", [None, "", "  ", 5, b"\xff"])
@pytest.mark.parametrize(
    "content",
    [
        "<USER_REQUEST>\nword\n" + "word " * 40 + "</USER_REQUEST>\n<META>x</META>",
        "word " * 40,
        "<USER_REQUEST>" + "word " * 40,
        "<META>x</META>\n<USER_REQUEST>" + "word " * 40 + "</USER_REQUEST>",
    ],
)
def test_title_falls_back_to_first_user_text(adapter, account, title, content):
    agy_database(account.home, _row(title=title))
    path = agy_transcript(account.home, "a1", content)

    assert adapter.read_session(path).title == "word " * 16


def test_long_title_is_cut(adapter, account):
    agy_database(account.home, _row(title="word\n" * 40))
    path = agy_transcript(account.home, "a1", "Hi")

    assert adapter.read_session(path).title == "word " * 16


def test_empty_title_falls_back_to_the_session_id(adapter, account):
    path = agy_transcript(account.home, "a1", WORK)

    assert adapter.read_session(path).title == "a1"


def test_a_marker_gives_the_id_of_its_brief(adapter, account):
    path = agy_transcript(account.home, "a1", WORK)

    session = adapter.read_session(path)

    assert (session.marker, session.marker_id) == (Label.WORK, "b1")


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        ([f"<USER_REQUEST>{PERSONAL}\nGo</USER_REQUEST>"], Label.PERSONAL),
        ([f"<USER_REQUEST>\n{PERSONAL}\n</USER_REQUEST><M>x</M>"], Label.PERSONAL),
        ([f"<USER_REQUEST>Hi</USER_REQUEST><M>\n{PERSONAL}\n</M>"], None),
        ([f"<USER_REQUEST>{PERSONAL}\n</USER_REQUEST><M>{WORK}</M>"], Label.WORK),
        ([f"<USER_REQUEST> </USER_REQUEST><M>{WORK}</M>", PERSONAL], Label.WORK),
        (["Hi", WORK], None),
    ],
)
def test_markers(adapter, account, contents, expected):
    path = agy_transcript(account.home, "a1", *contents)

    assert adapter.read_session(path).marker is expected


def test_skips_unknown_and_truncated_records(adapter, account):
    path = write_records(
        agy_transcript(account.home, "a1"),
        {"type": "PLANNER_RESPONSE", "content": 'about "USER_INPUT"'},
        'not json "USER_INPUT"',
        '["USER_INPUT"]',
        {"type": "USER_INPUT"},
        {"type": "USER_INPUT", "content": 7},
        {"type": "USER_INPUT", "content": "Hello"},
        '{"type":"USER_INPUT","content":"cut',
    )

    assert adapter.read_session(path).title == "Hello"


def test_no_user_input_returns_none(adapter, account):
    agy_database(account.home, _row())

    assert adapter.read_session(agy_transcript(account.home, "a1")) is None


def test_unreadable_file_is_an_error(adapter, account):
    path = agy_transcript(account.home, "a1", "Hi")
    path.unlink()

    with pytest.raises(OSError):
        adapter.read_session(path)


def test_unparsable_user_line_leaves_an_unidentified_owner(adapter, account):
    cut = '{"type":"USER_INPUT","content":"' + WORK
    path = agy_transcript(account.home, "a1", "Hi")
    whole = path.read_text()

    path.write_text(f"{cut}\n{whole}")
    assert adapter.read_session(path).owners == ("",)
    path.write_text(f"{whole}{cut}\n")
    assert adapter.read_session(path).owners == ()


@pytest.mark.parametrize("time", [None, "yesterday", 5, "9999-99-99"])
def test_unusable_time_falls_back_to_the_file(adapter, account, time):
    agy_database(account.home, _row(time=time))
    path = agy_transcript(account.home, "a1", "Hi")
    os.utime(path, (1000, 2000))

    assert adapter.read_session(path).updated == 2000


def test_sessions_of_one_folder(adapter, account, home):
    repo = home / "my repo#1"
    repo.mkdir()
    (home / "link").symlink_to(repo)
    uri = repo.as_uri()
    agy_database(
        account.home,
        _row("one", uris=json.dumps(["file:///other", uri])),
        _row("two", uris=json.dumps([(home / "link").as_uri()])),
        _row("three", uris='["file:///other"]'),
        _row("inside", uris=json.dumps([f"{uri}/sub"])),
        _row("remote", uris=json.dumps([uri.replace("file", "http")])),
        *(
            _row(f"bad{number}", uris=uris)
            for number, uris in enumerate(
                [None, "", "{", "{}", "[1, null]", '["file:///a%00b"]', 3]
            )
        ),
    )

    ids = {path.parents[2].name for path in adapter.sessions(account, repo)}

    assert ids == {"one", "two"}
    assert len(list(adapter.sessions(account, None))) == 12


def test_ids_that_leave_the_folder_are_ignored(adapter, account):
    rows = [_row(bad) for bad in ("../x", "/etc", "..", "", "a\0b", "--x", None)]
    agy_database(account.home, *rows)

    assert list(adapter.sessions(account, None)) == []


def test_missing_or_malformed_database_gives_no_sessions(adapter, account):
    assert list(adapter.sessions(account, None)) == []
    account.home.mkdir(parents=True)
    assert list(adapter.sessions(account, None)) == []
    assert list(account.home.iterdir()) == []

    database = account.home / "conversation_summaries.db"
    database.write_bytes(b"not a database" * 100)
    assert list(adapter.sessions(account, None)) == []

    database.unlink()
    with closing(sqlite3.connect(database)) as connection, connection:
        connection.execute("CREATE TABLE conversation_summaries (conversation_id)")
    assert list(adapter.sessions(account, None)) == []


def test_only_the_summaries_table_is_read(adapter, account):
    path = agy_database(account.home, _row())
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute(
            "CREATE TABLE a_decoy AS SELECT 'decoy' AS conversation_id, title,"
            " last_modified_time, workspace_uris FROM conversation_summaries"
        )

    ids = [found.parents[2].name for found in adapter.sessions(account, None)]
    assert ids == ["a1"]

    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("DROP TABLE conversation_summaries")
    assert list(adapter.sessions(account, None)) == []


def _copies(home):
    """What is left of the copies that were read."""
    state = home / ".local" / "state" / "cerberus"
    return [path.name for path in state.iterdir()]


def test_a_locked_database_is_read_without_waiting(adapter, account, home):
    path = agy_database(account.home, _row())
    with closing(sqlite3.connect(path, isolation_level=None)) as holder:
        holder.execute("BEGIN EXCLUSIVE")
        assert len(list(adapter.sessions(account, None))) == 1

    assert _copies(home) == []


def test_a_live_writer_finds_its_folder_as_it_was(adapter, account, home):
    path = agy_database(account.home, _row(), journal="wal")
    transcript = agy_transcript(account.home, "a1", "Hi")
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("UPDATE conversation_summaries SET title = 'New'")
        writer.commit()
        names = {entry.name for entry in account.home.iterdir()}
        assert {f"{path.name}-wal", f"{path.name}-shm"} <= names
        before = tree_hash(account.home)

        assert adapter.read_session(transcript).title == "New"
        assert list(adapter.sessions(account, None)) == [transcript]

        assert tree_hash(account.home) == before
    assert _copies(home) == []


def test_only_a_private_copy_is_opened(adapter, account, home, monkeypatch):
    agy_database(account.home, _row())
    real, opened = sqlite3.connect, []

    def recording(database, *args, **kwargs):
        folder = Path(database).parent
        opened.append((folder, stat.S_IMODE(folder.stat().st_mode)))
        return real(database, *args, **kwargs)

    monkeypatch.setattr(agy.sqlite3, "connect", recording)
    assert len(list(adapter.sessions(account, None))) == 1

    [(folder, mode)] = opened
    assert folder.is_relative_to(home / ".local" / "state" / "cerberus")
    assert mode == 0o700


def test_what_is_not_committed_yet_is_not_read(adapter, account):
    path = agy_database(account.home, *(_row(f"a{n}", "x" * 500) for n in range(300)))
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        writer.execute("PRAGMA cache_size = 1")  # so that changes reach the file
        before = path.read_bytes()
        writer.execute("BEGIN")
        writer.execute("UPDATE conversation_summaries SET title = 'half done'")
        assert path.read_bytes() != before

        rows = adapter.conversations(account, None).values()

        assert len(rows) == 300
        assert {row.title for row in rows} == {"x" * 80}
        writer.execute("ROLLBACK")


@pytest.fixture
def no_pause(monkeypatch):
    monkeypatch.setattr(agy.time, "sleep", lambda seconds: None)


@pytest.fixture
def after_copying(monkeypatch):
    """Do something right after each file is copied. Gives what was copied."""
    real, copied = agy._copy_file, []

    def install(act):
        def copy(source, target):
            real(source, target)
            copied.append(source)
            act(len(copied))

        monkeypatch.setattr(agy, "_copy_file", copy)
        return copied

    return install


def test_a_list_that_changes_is_copied_again(
    adapter, account, home, after_copying, no_pause
):
    path = agy_database(account.home, _row())
    copied = after_copying(lambda n: n < 3 and os.utime(path, (n, n)))

    assert len(list(adapter.sessions(account, None))) == 1
    assert len(copied) == 3
    assert _copies(home) == []


def test_a_list_that_keeps_changing_is_an_error(
    adapter, account, home, after_copying, monkeypatch
):
    pauses = []
    monkeypatch.setattr(agy.time, "sleep", pauses.append)
    path = agy_database(account.home, _row())
    after_copying(lambda n: os.utime(path, (n, n)))

    with pytest.raises(OSError, match="keeps writing"):
        adapter.sessions(account, None)
    assert 0 < sum(pauses) <= 0.2
    assert _copies(home) == []


def test_a_log_that_goes_while_copying_is_tried_again(
    adapter, account, monkeypatch, no_pause
):
    path = agy_database(account.home, _row())
    log = path.with_name(f"{path.name}-wal")
    log.touch()
    real = agy._copy_file

    def copy(source, target):
        log.unlink(missing_ok=True)
        real(source, target)

    monkeypatch.setattr(agy, "_copy_file", copy)

    assert len(list(adapter.sessions(account, None))) == 1


def test_a_full_disk_is_an_error(adapter, account, monkeypatch):
    agy_database(account.home, _row())

    def full(source, target):
        raise OSError(errno.ENOSPC, "No space left on device", str(target))

    monkeypatch.setattr(agy, "_copy_file", full)

    with pytest.raises(OSError) as caught:
        adapter.sessions(account, None)
    assert str(caught.value) == "cannot copy agy's list: No space left on device"


def test_trouble_with_the_copy_is_an_error(adapter, account, monkeypatch):
    agy_database(account.home, _row())

    def full(*args):
        error = sqlite3.OperationalError("database or disk is full")
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
        raise error

    monkeypatch.setattr(agy.sqlite3, "connect", full)

    with pytest.raises(OSError, match="cannot read the copy"):
        adapter.sessions(account, None)


def test_a_huge_list_is_not_copied(adapter, account, home):
    path = agy_database(account.home, _row())
    with open(path.with_name(f"{path.name}-wal"), "wb") as file:
        file.truncate(256 * 1024 * 1024)  # which takes no space

    with pytest.raises(OSError, match="^agy's list is too large to read$"):
        adapter.sessions(account, None)
    assert _copies(home) == []


def test_copied_files_are_private(adapter, account, home, monkeypatch):
    agy_database(account.home, _row(), journal="wal").chmod(0o644)
    real, modes = sqlite3.connect, []

    def recording(database, *args, **kwargs):
        modes.append(stat.S_IMODE(Path(database).stat().st_mode))
        return real(database, *args, **kwargs)

    monkeypatch.setattr(agy.sqlite3, "connect", recording)
    adapter.sessions(account, None)

    assert modes == [0o600]


@pytest.mark.parametrize(
    ("items", "expected"),
    [
        (["user"], True),
        ([], True),
        (["model"], False),
        (["else"], False),
    ],
)
def test_untyped_is_told_from_unknown(adapter, account, items, expected):
    records = {
        "user": {"type": "USER_INPUT", "content": " "},
        "model": {"type": "PLANNER_RESPONSE", "content": "Hi"},
        "else": {"kind": "new"},
    }
    path = agy_transcript(account.home, "a1")
    write_records(path, *(records[item] for item in items))

    assert adapter.read_session(path) is None
    assert adapter.is_untyped(path) is expected


@pytest.mark.parametrize("journal", ["delete", "wal"])
def test_database_folder_is_left_as_it_was(adapter, account, journal):
    path = agy_database(account.home, _row(), journal=journal)
    transcript = agy_transcript(account.home, "a1", "Hi")
    before = path.read_bytes()
    names = {entry.name for entry in account.home.iterdir()}

    assert list(adapter.sessions(account, None)) == [transcript]
    assert adapter.read_session(transcript).title == "Title"
    assert path.read_bytes() == before
    assert {entry.name for entry in account.home.iterdir()} == names


def test_symlinked_database_is_left_as_it_was(adapter, account, home):
    path = agy_database(home / "real", _row(), journal="wal")
    account.home.mkdir(parents=True)
    (account.home / path.name).symlink_to(path)
    assert len(list(adapter.sessions(account, None))) == 1
    assert list(path.parent.iterdir()) == [path]

    with closing(sqlite3.connect(path)) as writer:
        writer.execute("DELETE FROM conversation_summaries")
        writer.commit()
        assert list(adapter.sessions(account, None)) == []


def test_sees_rows_still_in_the_write_ahead_log(adapter, account):
    path = agy_database(account.home, _row(), journal="wal")
    with closing(sqlite3.connect(path)) as writer:
        writer.execute(
            "INSERT INTO conversation_summaries VALUES ('a2', 'x', 'y', '[]')"
        )
        writer.commit()

        assert len(list(adapter.sessions(account, None))) == 2


def test_home_with_special_characters(adapter, home):
    account = Account("agy", Tool.AGY, Label.WORK, home / "a?b#c%20d")
    agy_database(account.home, _row())

    assert len(list(adapter.sessions(account, None))) == 1


def test_connections_are_closed(adapter, account, monkeypatch):
    opened = []
    real = sqlite3.connect

    def recording(*args, **kwargs):
        opened.append(real(*args, **kwargs))
        return opened[-1]

    path = agy_database(account.home, _row())
    transcript = agy_transcript(account.home, "a1", "Hi")
    monkeypatch.setattr(agy.sqlite3, "connect", recording)
    list(adapter.sessions(account, None))
    adapter.read_session(transcript)
    path.write_bytes(b"not a database" * 100)
    list(adapter.sessions(account, None))

    assert len(opened) == 3
    for connection in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")


@not_root
@pytest.mark.parametrize("folder", [".", "brain"])
def test_unlistable_folder_is_not_taken_as_empty(adapter, account, locked, folder):
    agy_database(account.home, _row())
    agy_transcript(account.home, "a1", "Hi")
    locked(account.home / folder)

    with pytest.raises(OSError):
        list(adapter.sessions(account, None))
