import builtins
import io
import json
import os
import sqlite3
import time
from dataclasses import replace
from pathlib import Path

import pytest
from fakes import (
    AGY_TIME,
    agy_database,
    agy_transcript,
    codex_meta,
    codex_user,
    fail_open_once,
    not_root,
    write_records,
)

from cerberus import sessions
from cerberus.adapters import adapter_for, agy
from cerberus.adapters.base import Transcript
from cerberus.adapters.claude import project_dir_name
from cerberus.brief import Brief
from cerberus.brief_store import keep
from cerberus.models import Account, Label, Session, Tool
from cerberus.sessions import SessionIndex

WORK = "<!-- cerberus-brief id=b1 label=work -->"
CACHE = ".local/state/cerberus/sessions.json"


@pytest.fixture
def repo(home):
    path = home / "repo"
    path.mkdir()
    return path


@pytest.fixture
def accounts(store, home):
    """Every account, saved. Labels are given to IDs acct-w and acct-p."""
    found = {
        "work": Account("work", Tool.CLAUDE, Label.WORK, home / ".claude-work"),
        "personal": Account("personal", Tool.CLAUDE, Label.PERSONAL, home / ".claude"),
        "codex": Account("codex", Tool.CODEX, Label.WORK, home / ".codex"),
        "agy": Account("agy", Tool.AGY, Label.PERSONAL, home / ".gemini"),
    }
    for account in found.values():
        account.home.mkdir(parents=True, exist_ok=True)
        store.save_account(account)
    for tool in (Tool.CLAUDE, Tool.CODEX):
        store.set_identity_label(tool, "acct-w", Label.WORK)
        store.set_identity_label(tool, "acct-p", Label.PERSONAL)
    return found


@pytest.fixture
def index(store):
    return SessionIndex(store)


def _claude(account, repo, name="s1", text="Hi", owners=(), mtime=1000):
    path = write_records(
        account.home / "projects" / project_dir_name(repo) / f"{name}.jsonl",
        {"type": "user", "cwd": str(repo), "message": {"content": text}},
        *({"type": "session-owner", "accountUuid": owner} for owner in owners),
    )
    os.utime(path, (mtime, mtime))
    return path


def _codex(account, repo, name="c1", owner="acct-w", text="Hi", mtime=1000):
    path = write_records(
        account.home / "sessions/2026/12/25" / f"{name}.jsonl",
        codex_meta(name, str(repo), owner),
        codex_user(text),
    )
    os.utime(path, (mtime, mtime))
    return path


def _agy(account, repo, title="Title", time=AGY_TIME, text="Hi"):
    agy_database(account.home, ("a1", title, time, json.dumps([repo.as_uri()])))
    return agy_transcript(account.home, "a1", text)


def _history(account, *ids):
    write_records(account.home / "history.jsonl", *({"sessionId": i} for i in ids))


def _share_projects(accounts):
    (accounts["personal"].home / "projects").mkdir(parents=True, exist_ok=True)
    accounts["work"].home.mkdir(exist_ok=True)
    link = accounts["work"].home / "projects"
    link.symlink_to(accounts["personal"].home / "projects")


@pytest.fixture
def reads(monkeypatch):
    """The paths of the transcripts that are read, each time."""
    paths = []
    real = Transcript.read

    def counting(self, path):
        paths.append(path)
        return real(self, path)

    monkeypatch.setattr(Transcript, "read", counting)
    return paths


def _only(index, account):
    (session,) = index.list(account)
    return session


def test_lists_newest_first_and_by_folder(index, accounts, repo, home):
    _claude(accounts["work"], repo, "old", mtime=1000)
    _claude(accounts["work"], repo, "new", mtime=3000)
    _claude(accounts["work"], home / "other", "else", mtime=2000)

    assert [s.id for s in index.list(accounts["work"])] == ["new", "else", "old"]
    assert [s.id for s in index.list(accounts["work"], repo)] == ["new", "old"]


def test_work_prompt_history_beats_personal_owner(index, accounts, repo):
    _claude(accounts["personal"], repo, owners=["acct-p"])
    _history(accounts["work"], "s1")
    _history(accounts["personal"], "s1")
    session = _only(index, accounts["personal"])

    evidence = index.evidence(session, accounts["personal"])

    assert sorted(evidence) == [Label.PERSONAL, Label.PERSONAL, Label.WORK]
    assert index.label(session, accounts["personal"]) is Label.WORK


def test_personal_owner_and_history_is_personal(index, accounts, repo):
    _claude(accounts["personal"], repo, owners=["acct-p"])
    _history(accounts["personal"], "s1")
    _history(accounts["work"], "another")
    session = _only(index, accounts["personal"])

    assert index.label(session, accounts["personal"]) is Label.PERSONAL


def test_no_owner_and_no_history_is_unknown(index, accounts, repo):
    _claude(accounts["personal"], repo)
    session = _only(index, accounts["personal"])

    assert index.evidence(session, accounts["personal"]) == ()
    assert index.label(session, accounts["personal"]) is Label.UNKNOWN


@pytest.mark.parametrize(
    ("owner", "expected"),
    [
        ("acct-w", Label.WORK),
        ("acct-p", Label.PERSONAL),
        ("acct-new", Label.UNKNOWN),
        (None, Label.UNKNOWN),
    ],
)
def test_codex_label_is_from_its_owner(index, accounts, repo, owner, expected):
    _codex(accounts["codex"], repo, owner=owner)
    _history(accounts["work"], "c1")
    session = _only(index, accounts["codex"])

    assert index.label(session, accounts["codex"]) is expected


def test_unknown_codex_owner_is_unknown(index, accounts, repo):
    _codex(accounts["codex"], repo, owner="acct-new")
    session = _only(index, accounts["codex"])

    assert index.evidence(session, accounts["codex"]) == (Label.UNKNOWN,)


def test_agy_uses_account_label(index, accounts, repo):
    _agy(accounts["agy"], repo)
    session = _only(index, accounts["agy"])

    assert index.label(session, accounts["agy"]) is Label.PERSONAL
    work = replace(accounts["agy"], label=Label.WORK)
    assert index.label(session, work) is Label.WORK


def test_marker_labels_session(index, accounts, repo):
    _claude(accounts["personal"], repo, text=f"{WORK}\nGo", owners=["acct-p"])
    _agy(accounts["agy"], repo, text=WORK)

    for name in ("personal", "agy"):
        session = _only(index, accounts[name])
        assert index.label(session, accounts[name]) is Label.WORK


NEVER_ISSUED = "0" * 16
OTHER_ID = "1" * 16


def _issue(store, label):
    source = Session("source", Tool.CLAUDE, Path("/invented"), None, "", 0, 0)
    return keep(store, Brief("Brief", "basic", 0, False), label, source).id


def _marker(brief_id, label):
    return f"<!-- cerberus-brief id={brief_id} label={label} -->"


@pytest.mark.parametrize("written", Label)
@pytest.mark.parametrize("recorded", Label)
def test_an_issued_marker_counts_as_what_was_recorded(
    index, store, accounts, repo, recorded, written
):
    text = f"{_marker(_issue(store, recorded), written)}\nGo"
    _codex(accounts["codex"], repo, owner="acct-p", text=text)
    session = _only(index, accounts["codex"])

    assert index.evidence(session, accounts["codex"]) == (Label.PERSONAL, recorded)
    assert index.label(session, accounts["codex"]) is recorded


@pytest.mark.parametrize("record", ["none", "without it", "damaged"])
@pytest.mark.parametrize(
    ("written", "expected"),
    [
        (Label.WORK, Label.WORK),
        (Label.UNKNOWN, Label.UNKNOWN),
        (Label.PERSONAL, Label.UNKNOWN),
    ],
)
def test_a_marker_that_was_not_issued_is_never_personal(
    index, store, accounts, repo, record, written, expected
):
    marked = NEVER_ISSUED
    if record != "none":
        brief_id = _issue(store, Label.PERSONAL)
    if record == "damaged":
        marked = brief_id
        (store.state_folder / "briefs.json").write_text("{")
    _claude(
        accounts["personal"], repo, text=_marker(marked, written), owners=["acct-p"]
    )
    session = _only(index, accounts["personal"])

    assert index.label(session, accounts["personal"]) is expected


def test_a_forged_personal_marker_keeps_a_work_session_work(
    index, store, accounts, repo
):
    for brief_id in (NEVER_ISSUED, _issue(store, Label.PERSONAL)):
        text = _marker(brief_id, "personal")
        _claude(accounts["personal"], repo, text=text, owners=["acct-w"])
        session = _only(index, accounts["personal"])
        assert index.label(session, accounts["personal"]) is Label.WORK


@pytest.mark.parametrize(
    ("written", "expected"),
    [(Label.WORK, Label.WORK), (Label.UNKNOWN, Label.UNKNOWN)],
)
def test_markers_of_two_briefs_do_not_count_as_one_of_them(
    index, store, accounts, repo, written, expected
):
    first, second = (_issue(store, Label.PERSONAL) for _ in range(2))
    text = f"{_marker(first, 'personal')}\n{_marker(second, written)}"
    _claude(accounts["personal"], repo, text=text, owners=["acct-p"])
    session = _only(index, accounts["personal"])

    assert session.marker_id is None
    assert index.label(session, accounts["personal"]) is expected


def test_a_brief_issued_later_counts_without_reading_the_session_again(
    store, accounts, repo, reads, monkeypatch
):
    monkeypatch.setattr("cerberus.brief_store.secrets.token_hex", lambda _: OTHER_ID)
    text = _marker(OTHER_ID, "personal")
    _claude(accounts["personal"], repo, text=text, owners=["acct-p"])
    index = SessionIndex(store)
    session = _only(index, accounts["personal"])
    assert index.label(session, accounts["personal"]) is Label.UNKNOWN

    _issue(store, Label.PERSONAL)

    for each in (index, SessionIndex(store)):
        session = _only(each, accounts["personal"])
        assert each.label(session, accounts["personal"]) is Label.PERSONAL
    assert len(reads) == 1


def test_a_cache_from_before_brief_ids_is_read_again(
    store, accounts, repo, home, reads
):
    text = _marker(_issue(store, Label.PERSONAL), "personal")
    _claude(accounts["personal"], repo, text=text, owners=["acct-p"])
    expected = _only(SessionIndex(store), accounts["personal"])
    cache = home / CACHE
    data = json.loads(cache.read_text())
    ((entry),) = data["entries"].values()
    del entry["session"]["marker_id"]
    cache.write_text(json.dumps({**data, "version": 5}))

    index = SessionIndex(store)
    session = _only(index, accounts["personal"])

    assert session == expected and len(reads) == 2
    assert index.label(session, accounts["personal"]) is Label.PERSONAL
    assert json.loads(cache.read_text())["version"] == 6


def test_shared_projects_folder_is_not_evidence(index, accounts, repo):
    _share_projects(accounts)
    _claude(accounts["personal"], repo, owners=["acct-p"])

    for name in ("personal", "work"):
        session = _only(index, accounts[name])
        assert index.label(session, accounts[name]) is Label.PERSONAL


def test_unreadable_history_is_unknown_evidence(index, accounts, repo):
    _claude(accounts["personal"], repo, owners=["acct-p"])
    (accounts["work"].home / "history.jsonl").mkdir(parents=True)
    session = _only(index, accounts["personal"])

    assert index.label(session, accounts["personal"]) is Label.UNKNOWN


def test_each_history_is_read_once(index, accounts, repo, monkeypatch):
    read = []
    real = sessions.prompt_history
    monkeypatch.setattr(
        sessions, "prompt_history", lambda a: read.append(a.name) or real(a)
    )
    _claude(accounts["personal"], repo)
    (accounts["work"].home / "history.jsonl").mkdir(parents=True)
    session = _only(index, accounts["personal"])

    for _ in range(3):
        index.label(session, accounts["personal"])

    assert sorted(read) == ["personal", "work"]


def test_changed_identity_label_applies_to_cached_sessions(
    index, accounts, repo, store
):
    _codex(accounts["codex"], repo, owner="acct-new")
    _only(index, accounts["codex"])
    store.set_identity_label(Tool.CODEX, "acct-new", Label.PERSONAL)
    fresh = SessionIndex(store)

    label = fresh.label(_only(fresh, accounts["codex"]), accounts["codex"])

    assert label is Label.PERSONAL


def test_cache_skips_unchanged_files(accounts, repo, store, reads):
    _claude(accounts["personal"], repo, text=WORK, owners=["acct-p", "acct-w"])
    _claude(accounts["personal"], repo, "empty", text="<injected>")
    _codex(accounts["codex"], repo, owner=None)
    _agy(accounts["agy"], repo)
    names = ("personal", "codex", "agy")
    first = [SessionIndex(store).list(accounts[name]) for name in names]
    assert len(reads) == 4

    second = [SessionIndex(store).list(accounts[name]) for name in names]

    assert second == first
    assert len(reads) == 4


@pytest.mark.parametrize("change", ["size", "mtime"])
def test_changed_file_is_read_again(index, accounts, repo, reads, change):
    path = _claude(accounts["work"], repo, text="First")
    index.list(accounts["work"])

    if change == "size":
        _claude(accounts["work"], repo, text="Second one")
    else:
        _claude(accounts["work"], repo, text="Again")
        os.utime(path, ns=(0, path.stat().st_mtime_ns + 1))

    assert _only(index, accounts["work"]).title != "First"
    assert reads == [path, path]


def test_new_agy_title_is_read_again(index, accounts, repo, reads):
    path = _agy(accounts["agy"], repo, title="Before")
    index.list(accounts["agy"])
    _agy(accounts["agy"], repo, title="After", time=AGY_TIME.replace("25", "26", 1))
    os.utime(path, (1, 1))
    index.list(accounts["agy"])
    _agy(accounts["agy"], repo, title="Last", time=AGY_TIME)
    os.utime(path, (1, 1))

    assert _only(index, accounts["agy"]).title == "Last"
    assert len(reads) == 3


def test_agy_database_is_opened_once_per_listing(index, accounts, repo, monkeypatch):
    home = accounts["agy"].home
    rows = [(f"a{n}", f"Title {n}", AGY_TIME, "[]") for n in range(3)]
    agy_database(home, *rows)
    for conversation, *_ in rows:
        agy_transcript(home, conversation, "Hi")
    opened = []
    real = sqlite3.connect
    monkeypatch.setattr(
        agy.sqlite3, "connect", lambda *a, **k: opened.append(a) or real(*a, **k)
    )

    titles = {session.title for session in index.list(accounts["agy"])}

    assert titles == {"Title 0", "Title 1", "Title 2"}
    assert len(opened) == 1


def test_agy_session_without_a_usable_time_is_read_again(index, accounts, repo):
    path = _agy(accounts["agy"], repo, title="Before", time="unusable")
    index.list(accounts["agy"])
    times = path.stat()
    _agy(accounts["agy"], repo, title="After", time="unusable")
    os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))

    assert _only(index, accounts["agy"]).title == "After"


@pytest.mark.parametrize(
    ("name", "make"), [("work", _claude), ("codex", _codex), ("agy", _agy)]
)
def test_file_that_could_not_be_opened_is_read_next_time(
    index, accounts, repo, monkeypatch, name, make
):
    path = make(accounts[name], repo)
    fail_open_once(monkeypatch, path)

    assert index.list(accounts[name]) == []
    assert _only(index, accounts[name]).path == path


def _label_the_empty_id(home, label):
    """Put a label for "" in the store's file, which the store itself refuses."""
    file = home / ".local/state/cerberus/identities.json"
    data = json.loads(file.read_text())
    for labels in data["labels"].values():
        labels[""] = label.value
    file.write_text(json.dumps(data))


def _owner(value):
    return {"type": "session-owner", "accountUuid": value}


@pytest.mark.parametrize(
    ("owner", "expected"), [("acct-p", Label.UNKNOWN), ("acct-w", Label.WORK)]
)
@pytest.mark.parametrize("damaged", [_owner(None), '{"type":"session-owner","acc'])
def test_claude_owner_record_naming_nobody_is_unknown(
    index, accounts, repo, home, owner, expected, damaged
):
    _label_the_empty_id(home, Label.PERSONAL)
    folder = accounts["personal"].home / "projects" / project_dir_name(repo)
    message = {"type": "user", "message": {"content": "Hi"}}
    write_records(folder / "s1.jsonl", message, _owner(owner), damaged)
    session = _only(index, accounts["personal"])

    assert index.label(session, accounts["personal"]) is expected


@pytest.mark.parametrize(
    "metas",
    [
        (codex_meta(owner=None), codex_meta(owner="acct-p")),
        (codex_meta(owner="acct-p"), codex_meta(owner=None)),
        ('{"type":"session_meta","payload":{"id":"c', codex_meta(owner="acct-p")),
        (codex_meta(owner="acct-p"), '{"type":"session_meta","payload":{"id":"c'),
    ],
)
def test_codex_owner_record_naming_nobody_is_unknown(index, accounts, home, metas):
    _label_the_empty_id(home, Label.PERSONAL)
    folder = accounts["codex"].home / "sessions/2026/12/25"
    write_records(folder / "s.jsonl", *metas, codex_user("Hi"))
    session = _only(index, accounts["codex"])

    assert index.label(session, accounts["codex"]) is Label.UNKNOWN


def test_cut_off_user_line_with_a_work_marker_is_not_personal(index, accounts, repo):
    lines = {
        _claude(accounts["personal"], repo, owners=["acct-p"]): "user",
        _codex(accounts["codex"], repo, owner="acct-p"): "user",
        _agy(accounts["agy"], repo): "USER_INPUT",
    }
    for path, kind in lines.items():
        first, *rest = path.read_text().splitlines()
        cut = f'{{"type":"{kind}","content":"{WORK}'
        order = [first, cut, *rest] if "session_meta" in first else [cut, first, *rest]
        write_records(path, *order)

    for name in ("personal", "codex", "agy"):
        session = _only(index, accounts[name])
        assert index.label(session, accounts[name]) is Label.UNKNOWN


def test_run_together_history_lines_are_evidence(index, accounts, repo):
    _claude(accounts["personal"], repo, owners=["acct-p"])
    write_records(
        accounts["work"].home / "history.jsonl",
        '{"sessionId":"s0"}{"sessionId":"s1"}',
    )
    session = _only(index, accounts["personal"])

    assert index.label(session, accounts["personal"]) is Label.WORK


def test_cache_is_private(index, accounts, repo, home):
    _claude(accounts["work"], repo)
    index.list(accounts["work"])
    cache = home / CACHE

    assert cache.stat().st_mode & 0o777 == 0o600
    assert cache.parent.stat().st_mode & 0o777 == 0o700


def test_cache_holds_no_label_or_evidence(index, accounts, repo, home):
    _claude(accounts["work"], repo, owners=["acct-w"])
    _history(accounts["work"], "s1")
    index.label(_only(index, accounts["work"]), accounts["work"])

    ((entry),) = json.loads((home / CACHE).read_text())["entries"].values()
    assert '"work"' not in json.dumps(entry)


def _damage(change):
    """Edit the only entry of the cache file."""

    def apply(text):
        data = json.loads(text)
        (entry,) = data["entries"].values()
        change(data, entry)
        return json.dumps(data)

    return apply


@pytest.mark.parametrize(
    "damage",
    [
        lambda text: "{cut",
        lambda text: "[]",
        lambda text: "\udcff",
        lambda text: '{"version": 1, "entries": []}',
        lambda text: "[" * 100_000,
        _damage(lambda data, entry: data.update(version=0)),
        _damage(lambda data, entry: data.update(version=1)),
        _damage(lambda data, entry: data.update(version=2)),
        _damage(lambda data, entry: data.pop("version")),
        _damage(lambda data, entry: entry.pop("session")),
        _damage(lambda data, entry: entry["session"].pop("owners")),
        _damage(lambda data, entry: entry["session"].update(owners="acct-p")),
        _damage(lambda data, entry: entry["session"].update(owners=[3])),
        _damage(lambda data, entry: entry["session"].pop("parents")),
        _damage(lambda data, entry: entry["session"].update(parents="s2")),
        _damage(lambda data, entry: entry["session"].update(parents=[3])),
        _damage(lambda data, entry: entry.pop("typed")),
        _damage(lambda data, entry: entry.update(typed="yes")),
        _damage(lambda data, entry: entry["session"].update(marker="other")),
        _damage(lambda data, entry: entry["session"].pop("marker_id")),
        _damage(lambda data, entry: entry["session"].update(marker_id=3)),
        _damage(lambda data, entry: entry["session"].update(tool="other")),
        _damage(lambda data, entry: entry["session"].update(updated="x")),
        _damage(lambda data, entry: entry["session"].update(cwd=3)),
        _damage(lambda data, entry: entry["session"].update(title=None)),
        _damage(lambda data, entry: entry.update(session=3)),
        _damage(lambda data, entry: data.update(entries={"/x": 3})),
    ],
)
def test_unusable_cache_is_rebuilt(accounts, repo, store, home, reads, damage):
    _claude(accounts["work"], repo, owners=["acct-w"])
    expected = SessionIndex(store).list(accounts["work"])
    cache = home / CACHE
    good = cache.read_text()
    cache.write_bytes(damage(good).encode("utf-8", "surrogateescape"))

    assert SessionIndex(store).list(accounts["work"]) == expected
    assert len(reads) == 2
    entries = json.loads(cache.read_text())["entries"]
    assert json.loads(good)["entries"].items() <= entries.items()


@not_root
def test_unwritable_cache_does_not_stop_listing(index, accounts, repo, home):
    _claude(accounts["work"], repo)
    (home / CACHE).mkdir()

    assert _only(index, accounts["work"]).id == "s1"


@not_root
def test_unreadable_file_is_tried_again(index, accounts, repo, locked):
    path = _claude(accounts["work"], repo)
    mode = path.stat().st_mode
    locked(path)
    assert index.list(accounts["work"]) == []
    path.chmod(mode)

    assert _only(index, accounts["work"]).id == "s1"


def test_entries_of_removed_files_are_pruned(index, accounts, repo, home):
    gone = _claude(accounts["work"], repo, "gone")
    kept = _claude(accounts["work"], repo, "kept")
    other = _codex(accounts["codex"], repo)
    index.list(accounts["work"])
    index.list(accounts["codex"])
    gone.unlink()
    other.unlink()

    def cached():
        return set(json.loads((home / CACHE).read_text())["entries"])

    index.list(accounts["work"], repo)
    assert cached() == {str(gone), str(kept), str(other)}
    index.list(accounts["work"])
    assert cached() == {str(kept), str(other)}


def test_latest_elsewhere_finds_newer_codex_session(index, accounts, repo, home):
    _claude(accounts["work"], repo, mtime=1000)
    _codex(accounts["codex"], repo, "older", mtime=2000)
    _codex(accounts["codex"], repo, "newest", mtime=3000)
    _codex(accounts["codex"], home / "other", "elsewhere", mtime=4000)
    _claude(accounts["personal"], repo, "p", mtime=2500)

    account, session = index.latest_elsewhere(repo, accounts["work"], 1000)

    assert (account, session.id) == (accounts["codex"], "newest")
    assert index.latest_elsewhere(repo, accounts["work"], 3000) is None


def test_latest_elsewhere_ignores_the_account_itself(index, accounts, repo):
    _claude(accounts["work"], repo, mtime=5000)

    assert index.latest_elsewhere(repo, accounts["work"], 1000) is None


def test_latest_elsewhere_ignores_a_shared_folder(index, accounts, repo):
    _share_projects(accounts)
    _claude(accounts["personal"], repo, mtime=5000)

    assert index.latest_elsewhere(repo, accounts["work"], 1000) is None
    assert index.latest_elsewhere(repo, accounts["personal"], 1000) is None


@not_root
def test_unreadable_folder_is_an_error_only_for_the_asked_account(
    index, accounts, repo, locked
):
    _claude(accounts["work"], repo)
    _codex(accounts["codex"], repo, mtime=9000)
    _claude(accounts["personal"], repo, "p", mtime=5000)
    locked(accounts["codex"].home / "sessions")

    with pytest.raises(OSError):
        index.list(accounts["codex"])
    account, session = index.latest_elsewhere(repo, accounts["work"], 1000)
    assert (account.name, session.id) == ("personal", "p")


@not_root
def test_latest_elsewhere_needs_the_given_accounts_own_folder(
    index, accounts, repo, locked
):
    _claude(accounts["work"], repo)
    _codex(accounts["codex"], repo, mtime=9000)
    locked(accounts["work"].home / "projects")

    with pytest.raises(OSError):
        index.latest_elsewhere(repo, accounts["work"], 1000)


def test_agy_missing_or_damaged_database_gives_empty_list(index, accounts, repo):
    assert index.list(accounts["agy"]) == []

    _agy(accounts["agy"], repo)
    database = accounts["agy"].home / "conversation_summaries.db"
    database.write_bytes(b"not a database" * 100)
    assert index.list(accounts["agy"]) == []


def test_stale_copies_of_agys_list_are_removed(index, accounts, repo, store):
    _agy(accounts["agy"], repo)
    state = store.state_folder
    for name, age in (("agy-old", 3700), ("agy-new", 60), ("other-old", 3700)):
        (state / name / "0").mkdir(parents=True)
        when = time.time() - age
        os.utime(state / name, (when, when))
    (state / "agy-link").symlink_to(state / "other-old")

    assert len(index.list(accounts["agy"])) == 1

    left = {path.name for path in state.iterdir()}
    assert {"agy-new", "other-old", "agy-link"} <= left
    assert "agy-old" not in left


def test_agy_database_is_not_modified(index, accounts, repo):
    _agy(accounts["agy"], repo)
    database = accounts["agy"].home / "conversation_summaries.db"
    before = database.read_bytes()

    assert len(index.list(accounts["agy"], repo)) == 1
    assert database.read_bytes() == before


def test_missing_transcript_is_not_listed(index, accounts, repo):
    _agy(accounts["agy"], repo).unlink()

    assert index.list(accounts["agy"]) == []


def test_never_opens_login_files(index, accounts, repo, monkeypatch):
    names = {".credentials.json", "auth.json", "antigravity-oauth-token"}
    seen = []

    def record(module, name):
        real = getattr(module, name)

        def recording(file, *args, **kwargs):
            seen.append(Path(str(file)).name)
            return real(file, *args, **kwargs)

        monkeypatch.setattr(module, name, recording)

    for name in accounts:
        for login in names:
            write_records(accounts[name].home / login, "{cut").chmod(0)
    _claude(accounts["work"], repo)
    _codex(accounts["codex"], repo)
    _agy(accounts["agy"], repo)

    for module, name in ((builtins, "open"), (io, "open"), (os, "open")):
        record(module, name)
    for account in accounts.values():
        adapter_for(account.tool).identity(account)
        for session in index.list(account):
            index.label(session, account)

    assert {"s1.jsonl", "c1.jsonl", "transcript.jsonl"} <= set(seen)
    assert not names & set(seen)


def _colliding(home):
    """Three folders to which Claude gives one name."""
    return [home / "a" / "b-c", home / "a" / "b" / "c", home / "a" / "b_c"]


def test_list_drops_sessions_of_a_folder_with_a_colliding_name(index, accounts, home):
    asked, *others = _colliding(home)
    _claude(accounts["work"], asked, "mine", mtime=1000)
    for other in others:
        _claude(accounts["work"], other, other.name, mtime=2000)

    assert [s.id for s in index.list(accounts["work"], asked)] == ["mine"]
    assert [s.id for s in index.list(accounts["work"], others[0])] == ["c"]
    assert len(index.list(accounts["work"])) == 3


def test_latest_elsewhere_drops_colliding_names_too(index, accounts, home):
    asked, *others = _colliding(home)
    for other in others:
        _claude(accounts["personal"], other, other.name, mtime=2000)
    assert index.latest_elsewhere(asked, accounts["work"], 0) is None

    _claude(accounts["personal"], asked, "theirs", mtime=1000)
    _, session = index.latest_elsewhere(asked, accounts["work"], 0)
    assert session.id == "theirs"


def test_sessions_that_moved_or_name_no_folder_are_kept(index, accounts, repo, home):
    folder = accounts["work"].home / "projects" / project_dir_name(repo)
    said = {"type": "user", "message": {"content": "Hi"}}
    write_records(folder / "nowhere.jsonl", said)
    write_records(folder / "moved.jsonl", {**said, "cwd": str(home / "old-place")})

    found = {session.id for session in index.list(accounts["work"], repo)}
    assert found == {"nowhere", "moved"}


def test_a_link_to_the_folder_is_not_another_folder(index, accounts, home):
    real, link, _ = _colliding(home)
    real.mkdir(parents=True)
    link.parent.mkdir()
    link.symlink_to(real)
    _claude(accounts["work"], link, "s1")

    assert [s.id for s in index.list(accounts["work"], real)] == ["s1"]
