"""Sessions that got their content from others count what those say."""

import json
import os
import time

import pytest
from fakes import not_root, write_records

from cerberus.adapters.base import Transcript
from cerberus.models import Account, Label, Tool
from cerberus.sessions import SessionIndex

CACHE = ".local/state/cerberus/sessions.json"
PROJECT = "-repo"


@pytest.fixture
def work(home, store):
    account = Account("work", Tool.CLAUDE, Label.WORK, home / ".claude-work")
    store.save_account(account)
    store.set_identity_label(Tool.CLAUDE, "acct-w", Label.WORK)
    return account


@pytest.fixture
def personal(home, store):
    account = Account("personal", Tool.CLAUDE, Label.PERSONAL, home / ".claude")
    store.save_account(account)
    store.set_identity_label(Tool.CLAUDE, "acct-p", Label.PERSONAL)
    return account


@pytest.fixture
def index(store, work, personal):
    return SessionIndex(store)


@pytest.fixture
def opened(monkeypatch):
    """The name of each transcript that is read, each time."""
    names = []
    real = Transcript.read

    def counting(self, path):
        names.append(path.stem)
        return real(self, path)

    monkeypatch.setattr(Transcript, "read", counting)
    return names


def link(own, *parents, via="subprocess"):
    sessions = [
        {"id": parent, "type": "claude_code_session", "via": via} for parent in parents
    ]
    return {"type": "derived-from", "v": 1, "sessionId": own, "sessions": sessions}


def put(account, name, *owners, parents=(), typed=True, project=PROJECT):
    message = {"type": "user", "cwd": "/repo", "message": {"content": "Hi"}}
    return write_records(
        account.home / "projects" / project / f"{name}.jsonl",
        *([message] if typed else []),
        *({"type": "session-owner", "accountUuid": owner} for owner in owners),
        *([link(name, *parents)] if parents else []),
    )


def history(account, *ids):
    write_records(account.home / "history.jsonl", *({"sessionId": i} for i in ids))


def evidence(index, account, name="child"):
    (session,) = [s for s in index.list(account) if s.id == name]
    return set(index.evidence(session, account))


def label(index, account, name="child"):
    (session,) = [s for s in index.list(account) if s.id == name]
    return index.label(session, account)


@pytest.mark.parametrize(
    "owner, added",
    [("acct-w", {Label.WORK}), ("never-seen", {Label.UNKNOWN}), ("acct-p", set())],
)
def test_a_parent_adds_work_or_unknown_but_never_personal(
    index, personal, owner, added
):
    put(personal, "child", "acct-p", parents=["parent"])
    put(personal, "parent", owner)

    assert evidence(index, personal) == {Label.PERSONAL} | added


def test_a_personal_parent_leaves_an_unknown_child_unknown(index, personal):
    put(personal, "child", parents=["parent"])
    put(personal, "parent", "acct-p")

    assert evidence(index, personal) == set()
    assert label(index, personal) is Label.UNKNOWN


def test_a_parent_with_mixed_evidence_is_work(index, personal):
    put(personal, "child", "acct-p", parents=["parent"])
    put(personal, "parent", "acct-p", "acct-w", "never-seen")

    assert evidence(index, personal) == {Label.PERSONAL, Label.WORK}


def test_a_brief_marker_in_a_parent_counts(index, personal):
    marker = "<!-- cerberus-brief id=b1 label=work -->"
    put(personal, "child", "acct-p", parents=["parent"])
    write_records(
        personal.home / "projects" / PROJECT / "parent.jsonl",
        {"type": "user", "message": {"content": marker}},
        {"type": "session-owner", "accountUuid": "acct-p"},
    )

    assert label(index, personal) is Label.WORK


def test_a_work_grandparent_counts(index, personal):
    put(personal, "child", "acct-p", parents=["parent"])
    put(personal, "parent", "acct-p", parents=["grandparent"])
    put(personal, "grandparent", "acct-w")

    assert evidence(index, personal) == {Label.PERSONAL, Label.WORK}


def test_a_loop_ends(index, personal):
    put(personal, "child", "acct-p", parents=["parent"])
    put(personal, "parent", "acct-p", parents=["child"])

    assert label(index, personal) is Label.PERSONAL
    assert label(index, personal, "parent") is Label.PERSONAL


def test_a_link_to_itself_is_ignored(index, personal):
    put(personal, "child", "acct-p", parents=["child"])

    assert label(index, personal) is Label.PERSONAL


@pytest.mark.parametrize(
    "named_by, expected",
    [
        ((), Label.UNKNOWN),
        (("personal",), Label.PERSONAL),
        (("work",), Label.WORK),
        (("personal", "work"), Label.WORK),
    ],
)
def test_a_parent_without_a_file_goes_by_the_histories(
    index, work, personal, named_by, expected
):
    put(personal, "child", "acct-p", parents=["gone"])
    for account in (work, personal):
        history(account, *(["gone"] if account.name in named_by else []))

    assert label(index, personal) is expected


def test_a_parent_only_on_the_other_account_is_found(index, work, personal):
    put(personal, "child", "acct-p", parents=["parent"])
    put(work, "parent", "acct-w", project="-elsewhere")

    assert label(index, personal) is Label.WORK


def test_every_file_with_the_id_counts(index, work, personal):
    put(personal, "child", "acct-p", parents=["parent"])
    put(personal, "parent", "acct-p")
    put(personal, "parent", "acct-p", parents=["grandparent"], project="-other")
    put(work, "parent", "never-seen")
    put(work, "grandparent", "acct-w")

    assert evidence(index, personal) == set(Label)


def test_a_parent_nobody_typed_in_counts(index, personal):
    put(personal, "child", "acct-p", parents=["parent"])
    put(personal, "parent", "acct-w", typed=False)

    assert [s.id for s in index.list(personal)] == ["child"]
    assert label(index, personal) is Label.WORK


@not_root
def test_an_unreadable_parent_is_unknown(index, work, personal, locked):
    put(personal, "child", "acct-p", parents=["parent"])
    locked(put(personal, "parent", "acct-p"))
    assert evidence(index, personal) == {Label.PERSONAL, Label.UNKNOWN}


@not_root
def test_an_unreadable_parent_in_the_work_history_is_work(
    index, work, personal, locked
):
    put(personal, "child", "acct-p", parents=["parent"])
    locked(put(personal, "parent", "acct-p"))
    history(work, "parent")
    assert label(index, personal) is Label.WORK


@not_root
@pytest.mark.parametrize("folder", ["projects", f"projects/{PROJECT}"])
def test_an_unlistable_folder_is_unknown(index, work, personal, locked, folder):
    put(personal, "child", "acct-p", parents=["parent"])
    put(personal, "parent", "acct-p")
    put(work, "other")
    locked(work.home / folder)
    assert evidence(index, personal) == {Label.PERSONAL, Label.UNKNOWN}


@not_root
def test_an_unlistable_folder_does_not_hide_the_others(index, work, personal, locked):
    put(personal, "child", "acct-p", parents=["parent"])
    put(work, "parent", "acct-w")
    locked(put(work, "other", project="-locked").parent)
    assert label(index, personal) is Label.WORK


def test_a_broken_link_for_a_parent_is_unknown(index, personal):
    path = put(personal, "child", "acct-p", parents=["parent"])
    path.with_name("parent.jsonl").symlink_to("nothing")

    assert evidence(index, personal) == {Label.PERSONAL, Label.UNKNOWN}


def test_files_are_only_looked_for_if_there_is_a_parent(
    index, personal, monkeypatch, opened
):
    def fail(account):
        raise AssertionError("looked for files")

    monkeypatch.setattr("cerberus.ancestry.transcripts_by_id", fail)
    put(personal, "child", "acct-p", parents=["child"])

    assert label(index, personal) is Label.PERSONAL


def test_no_file_is_read_twice_in_a_run(index, store, work, personal, opened):
    """Not even through the link that makes two accounts share a history."""
    put(personal, "child", "acct-p", parents=["typed", "untyped"])
    put(personal, "second", "acct-p", parents=["typed", "untyped"])
    put(personal, "typed", "acct-p")
    put(personal, "untyped", "acct-p", typed=False)
    work.home.mkdir()
    (work.home / "projects").symlink_to(personal.home / "projects")

    for name in ("child", "second"):
        assert label(index, personal, name) is Label.PERSONAL
    assert sorted(opened) == ["child", "second", "typed", "untyped"]

    fresh = SessionIndex(store)
    assert label(fresh, personal) is Label.PERSONAL
    assert len(opened) == 4


def test_a_parent_that_is_not_listed_is_read_once(index, work, personal, opened):
    put(personal, "child", "acct-p", parents=["parent"])
    put(personal, "second", "acct-p", parents=["parent"])
    put(work, "parent", "acct-w")

    assert label(index, personal) is Label.WORK
    assert label(index, personal, "second") is Label.WORK
    assert opened.count("parent") == 1


def test_evidence_does_not_need_a_listing_first(index, store, personal, opened):
    put(personal, "child", "acct-p", parents=["parent"])
    put(personal, "parent", "acct-w")
    (session,) = [s for s in index.list(personal) if s.id == "child"]
    opened.clear()

    assert SessionIndex(store).label(session, personal) is Label.WORK
    assert opened == []


def test_a_cache_without_parents_is_read_again(index, store, home, personal, opened):
    put(personal, "child", "acct-p", parents=["parent"])
    put(personal, "parent", "acct-w")
    index.list(personal)
    data = json.loads((home / CACHE).read_text())
    assert data["version"] == 3
    for entry in data["entries"].values():
        del entry["session"]["parents"]
    (home / CACHE).write_text(json.dumps({**data, "version": 2}))
    opened.clear()

    assert label(SessionIndex(store), personal) is Label.WORK
    assert sorted(opened) == ["child", "parent"]


def test_many_cached_sessions_are_labelled_quickly(index, store, work, personal):
    for number in range(2250):
        parents = [f"s{number // 2}", f"s{number - 1}"] if number > 850 else []
        name = f"s{number}"
        put(personal, name, "acct-p", parents=parents, project=f"-p{number % 40}")
    index.list(personal)
    start = time.perf_counter()

    fresh = SessionIndex(store)
    labels = {fresh.label(s, personal) for s in fresh.list(personal)}

    assert labels == {Label.PERSONAL}
    assert time.perf_counter() - start < 3  # far more than it takes


def test_a_changed_parent_is_read_again(index, store, personal):
    put(personal, "child", "acct-p", parents=["parent"])
    path = put(personal, "parent", "acct-p")
    index.list(personal)
    put(personal, "parent", "acct-w")
    os.utime(path, (1, 1))

    assert label(SessionIndex(store), personal) is Label.WORK
