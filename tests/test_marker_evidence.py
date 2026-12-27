"""What a brief marker in a session says of whose content it is."""

import json
import os
import time
from itertools import product
from pathlib import Path

import pytest
from fakes import (
    AGY_TIME,
    agy_database,
    agy_transcript,
    codex_meta,
    codex_user,
    write_records,
)

from cerberus.adapters.base import BRIEF_MARKER
from cerberus.brief import Brief
from cerberus.brief_store import clear_old, keep
from cerberus.models import Account, Label, Session, Tool
from cerberus.policy import content_label
from cerberus.sessions import SessionIndex

WORK, PERSONAL, UNKNOWN = Label.WORK, Label.PERSONAL, Label.UNKNOWN
NEVER, UNREADABLE = "never issued", "unreadable"
RECORDS = (WORK, UNKNOWN, PERSONAL, NEVER, UNREADABLE)
# What the record says: the evidence of a marker written work, written unknown,
# written personal alone on the first line, and written personal elsewhere.
TABLE = {
    WORK: (WORK, WORK, WORK, WORK),
    UNKNOWN: (WORK, UNKNOWN, UNKNOWN, UNKNOWN),
    PERSONAL: (WORK, UNKNOWN, PERSONAL, None),
    NEVER: (WORK, UNKNOWN, UNKNOWN, None),
    UNREADABLE: (WORK, UNKNOWN, UNKNOWN, UNKNOWN),
}
LEADING = ("{}", "  {}  \nGo on")
ELSEWHERE = ("Hi\n{}", "{} go", "Hi\n{} go", "> {}", "See `{}` there")
CASES = [
    (record, written, text, row[column])
    for record, row in TABLE.items()
    for column, (written, texts) in enumerate(
        (
            (WORK, LEADING + ELSEWHERE),
            (UNKNOWN, LEADING + ELSEWHERE),
            (PERSONAL, LEADING),
            (PERSONAL, ELSEWHERE),
        )
    )
    for text in texts
]


def marker(brief_id, label):
    return f"<!-- cerberus-brief id={brief_id} label={label} -->"


class World:
    """A personal account of each tool, and sessions that personal logins own."""

    def __init__(self, home, store):
        self.store = store
        self.accounts = {
            tool: Account(str(tool), tool, PERSONAL, home / f".{tool}") for tool in Tool
        }
        for account in self.accounts.values():
            account.home.mkdir()
            store.save_account(account)
            store.set_identity_label(account.tool, "acct-p", PERSONAL)

    def issue(self, record):
        """The ID of a brief of which the record says this."""
        if record == NEVER:
            return "0" * 16
        source = Session("source", Tool.CLAUDE, Path("/invented"), None, "", 0, 0)
        label = PERSONAL if record == UNREADABLE else record
        return keep(self.store, Brief("Brief", "basic", 0, False), label, source)[0].id

    def clear(self, brief_id, days):
        """The brief, once it is so old."""
        when = time.time() - days * 86_400
        path = self.store.state_folder / "briefs" / f"{brief_id}.md"
        os.utime(path, (when, when))
        assert clear_old(self.store, time.time()) == 1 and not path.exists()

    def damage(self):
        (self.store.state_folder / "briefs.json").write_text("{")

    def session(self, tool, text, *, injected="", owner="acct-p"):
        home = self.accounts[tool].home
        if tool is Tool.AGY:
            content = f"<USER_REQUEST>{text}</USER_REQUEST><META>{injected}</META>"
            agy_database(home, ("s1", "", AGY_TIME, '["file:///repo"]'))
            agy_transcript(home, "s1", content)
        elif tool is Tool.CODEX:
            before = [codex_user(f"<x>{injected}")] if injected else []
            path = home / "sessions/2026/12/25/s1.jsonl"
            write_records(path, codex_meta(owner=owner), *before, codex_user(text))
        else:
            before = {"type": "user", "isMeta": True, "message": {"content": injected}}
            write_records(
                home / "projects/-repo/s1.jsonl",
                {"type": "session-owner", "accountUuid": owner},
                *([before] if injected else []),
                {"type": "user", "message": {"content": text}},
            )

    def look(self, tool):
        index, account = SessionIndex(self.store), self.accounts[tool]
        (session,) = index.list(account)
        return index.evidence(session, account), index.label(session, account)


@pytest.fixture
def world(home, store):
    return World(home, store)


@pytest.mark.parametrize("tool", Tool)
@pytest.mark.parametrize(("record", "written", "text", "expected"), CASES)
def test_every_cell_of_the_table(world, tool, record, written, text, expected):
    brief_id = world.issue(record)
    world.session(tool, text.format(marker(brief_id, written)))
    if record == UNREADABLE:
        world.damage()

    evidence, label = world.look(tool)

    marked = [expected] if expected else []
    assert sorted(evidence) == sorted([PERSONAL, *marked])
    assert label is content_label([PERSONAL, *marked])


@pytest.mark.parametrize("tool", Tool)
@pytest.mark.parametrize("record", RECORDS)
def test_a_personal_marker_that_a_tool_put_in_is_not_leading(world, tool, record):
    brief_id = world.issue(record)
    world.session(tool, "Hi", injected=marker(brief_id, PERSONAL))
    if record == UNREADABLE:
        world.damage()

    expected = TABLE[record][3]

    assert world.look(tool)[1] is (expected or PERSONAL)


@pytest.mark.parametrize("tool", Tool)
def test_every_marker_counts(world, tool):
    personal, work = world.issue(PERSONAL), world.issue(WORK)
    lines = [
        marker(personal, PERSONAL),
        marker(personal, UNKNOWN),
        marker("x", UNKNOWN),
        marker(work, PERSONAL),
    ]
    for count, label in enumerate((PERSONAL, UNKNOWN, UNKNOWN, WORK), 1):
        world.session(tool, "\n".join(lines[:count]))
        assert world.look(tool)[1] is label


def label_before(text, owner):
    """By the rule at e988730, before Cerberus kept a record of its briefs."""
    found = {Label(match[2]) for match in BRIEF_MARKER.finditer(text)}
    alone = BRIEF_MARKER.fullmatch(text.lstrip().split("\n", 1)[0].rstrip())
    written = next((label for label in (WORK, UNKNOWN) if label in found), None)
    if written is None and alone:
        written = PERSONAL
    return content_label([label for label in (owner, written) if label])


def test_no_label_is_weaker_than_before_there_was_a_record(world):
    ids = {record: world.issue(record) for record in RECORDS if record != UNREADABLE}
    one = [
        text.format(marker(ids[record], written))
        for record, written, text in product(ids, Label, LEADING + ELSEWHERE)
    ]
    few = [marker(ids[record], written) for record, written in product(ids, Label)]
    texts = [*one, *("\n".join(pair) for pair in product(few, few))]
    strength = (PERSONAL, UNKNOWN, WORK)
    owners = {"acct-p": PERSONAL, "nobody-known": UNKNOWN}

    def weaker():
        for text, (owner, label) in product(texts, owners.items()):
            world.session(Tool.CLAUDE, text, owner=owner)
            now, before = world.look(Tool.CLAUDE)[1], label_before(text, label)
            if strength.index(now) < strength.index(before):
                yield text, owner, now, before

    assert list(weaker()) == []
    world.damage()
    assert list(weaker()) == []


@pytest.mark.parametrize("tool", Tool)
def test_markers_come_back_from_the_cache(world, tool):
    lines = marker("b1", PERSONAL), f"See {marker('b2', WORK)}"
    world.session(tool, "\n".join(lines))
    index, account = SessionIndex(world.store), world.accounts[tool]
    (read,) = index.list(account)
    (cached,) = SessionIndex(world.store).list(account)

    assert cached == read
    found = [(m.brief_id, m.label, m.is_leading) for m in cached.markers]
    assert found == [("b1", PERSONAL, True), ("b2", WORK, False)]
    data = json.loads((world.store.state_folder / "sessions.json").read_text())
    assert data["version"] == 7


@pytest.mark.parametrize("tool", [Tool.CLAUDE, Tool.CODEX])
@pytest.mark.parametrize("label", Label)
def test_a_session_keeps_its_label_once_the_brief_is_cleared(world, tool, label):
    brief_id = world.issue(label)
    world.session(tool, f"{marker(brief_id, label)}\nGo on")
    before = world.look(tool)
    assert before[1] is label

    world.clear(brief_id, days=31)

    assert world.look(tool) == before
    record = json.loads((world.store.state_folder / "briefs.json").read_text())
    assert record["briefs"] == {brief_id: {"label": str(label)}}
