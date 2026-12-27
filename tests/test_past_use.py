"""Whose content a session is, once another login took over the account."""

import json
import os
import time
from itertools import permutations

import pytest
from fakes import fake_tool, not_root, write_records
from migration import no_claude

from cerberus import account_commands, launch
from cerberus.adapters.claude import ClaudeAdapter, project_dir_name
from cerberus.cli import main
from cerberus.migrate_plan import make_plan
from cerberus.models import Account, Label, Tool
from cerberus.sessions import SessionIndex
from cerberus.store import StoreError

__all__ = ["no_claude"]  # a fixture

LOGINS = {Label.PERSONAL: "pppppppp-home", Label.WORK: "wwwwwwww-work"}
OTHER = {Label.PERSONAL: Label.WORK, Label.WORK: Label.PERSONAL}
BOTH = pytest.mark.parametrize("label", [Label.PERSONAL, Label.WORK])


def sign_in(folder, login):
    folder.mkdir(parents=True, exist_ok=True)
    place = folder.parent if folder.name == ".claude" else folder
    state = {"oauthAccount": {"accountUuid": login}}
    (place / ".claude.json").write_text(json.dumps(state))


class Claude:
    """What Claude itself would do, and the commands that follow."""

    def __init__(self, home, store, repo):
        self.home, self.store, self.repo = home, store, repo
        self.folder = home / ".claude"
        self.questions, self.answer, self.starts = [], False, []

    def ask(self, lines, **options):
        assert options.get("default", False) is False
        self.questions.append("\n".join(lines))
        return self.answer

    def exec(self, _program, argv, _env):
        self.starts.append(argv)

    def add(self, name, label, folder=None, login=None):
        """An account with a login of its own."""
        folder = folder or self.folder
        sign_in(folder, login or LOGINS[label])
        assert self.command("add", name, label, folder) == 0
        return self.store.accounts()[name]

    def command(self, action, name, label=None, folder=None):
        argv = ["account", action, name]
        if action == "add":
            argv += ["--tool", "claude", "--label", label, "--home", str(folder)]
        elif action == "label":
            argv.append(label)
        return main(argv)

    def session(self, name, owner=None, folder=None, when=None, prompted=True):
        """A session, and the prompt in it that the history names."""
        folder = folder or self.folder
        path = folder / "projects" / project_dir_name(self.repo) / f"{name}.jsonl"
        records = [
            {"type": "user", "cwd": str(self.repo), "message": {"content": "Hi"}}
        ]
        if owner:
            records.append({"type": "session-owner", "accountUuid": owner})
        write_records(path, *records)
        if prompted:
            self.prompt(name, folder, when)
        return path

    def prompt(self, name, folder=None, when=None):
        """when is None for now, and False for a line that does not say."""
        line = {"display": "Hi", "sessionId": name}
        if when is not False:
            line["timestamp"] = int((time.time() if when is None else when) * 1000)
        with open((folder or self.folder) / "history.jsonl", "a") as file:
            file.write(json.dumps(line) + "\n")
        time.sleep(0.002)  # so that what follows is later, in whole milliseconds

    def label(self, name):
        """As a new Cerberus would tell it, wherever the file is now."""
        path = next(self.home.glob(f".claude*/projects/*/{name}.jsonl"))
        account = Account("any", Tool.CLAUDE, Label.UNKNOWN, path.parents[2])
        index = SessionIndex(self.store)
        return index.label(index.read_any(path), account)


@pytest.fixture
def claude(home, store, monkeypatch):
    fake_tool(home, "claude")
    monkeypatch.setattr(ClaudeAdapter, "signed_in", lambda self, account: True)
    monkeypatch.setenv("PATH", str(home / "bin"))
    repo = home / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    found = Claude(home, store, repo)
    monkeypatch.setattr(account_commands, "confirm", found.ask)
    monkeypatch.setitem(launch.start.__kwdefaults__, "ask", found.ask)
    monkeypatch.setitem(launch.start.__kwdefaults__, "exec_", found.exec)
    return found


# Another login


@BOTH
def test_labelling_a_new_login_leaves_past_sessions_as_they_were(claude, label, capsys):
    claude.add("claude", label)
    claude.session("owned", LOGINS[label])
    claude.session("ownerless")
    sign_in(claude.folder, "nnnnnnnn-new")
    claude.answer = True

    assert claude.command("label", "claude", OTHER[label]) == 0

    assert f"until now stay {label}" in capsys.readouterr().out
    assert claude.label("owned") is label
    # Nobody knows when exactly the login changed.
    unsure = Label.WORK if label is Label.WORK else Label.UNKNOWN
    assert claude.label("ownerless") is unsure
    assert len(claude.questions) == 1
    claude.answer = False
    assert main(["continue", "claude"]) == 1
    assert len(claude.questions) == 2 and claude.starts == []


@BOTH
def test_a_prompt_after_the_switch_counts_for_the_new_login_too(claude, label):
    claude.add("claude", label)
    claude.session("both", LOGINS[label])
    claude.session("before", LOGINS[label])
    sign_in(claude.folder, "nnnnnnnn-new")
    claude.answer = True
    claude.command("label", "claude", OTHER[label])

    claude.prompt("both")
    claude.session("new")

    assert claude.label("both") is Label.WORK
    assert claude.label("before") is label
    assert claude.label("new") is OTHER[label]


def test_a_clock_that_was_ahead_does_not_hide_a_prompt_after_the_switch(claude):
    claude.add("claude", Label.PERSONAL)
    ahead = time.time() + 3600
    claude.session("past", LOGINS[Label.PERSONAL], when=ahead)
    sign_in(claude.folder, LOGINS[Label.WORK])
    claude.answer = True
    claude.command("label", "claude", Label.WORK)

    claude.prompt("past")

    assert claude.label("past") is Label.WORK


def test_a_prompt_that_does_not_say_when_makes_a_past_session_unknown(claude):
    claude.add("claude", Label.PERSONAL)
    claude.session("past", LOGINS[Label.PERSONAL])
    sign_in(claude.folder, "nnnnnnnn-new")
    claude.answer = True
    claude.command("label", "claude", Label.WORK)

    claude.prompt("past", when=False)

    assert claude.label("past") is Label.UNKNOWN


@BOTH
def test_a_login_that_comes_back_does_not_claim_what_was_never_its_own(claude, label):
    claude.add("claude", label)
    claude.session("first", LOGINS[label])
    claude.answer = True
    for number, now in enumerate((OTHER[label], label, OTHER[label])):
        sign_in(claude.folder, LOGINS[now])
        assert claude.command("label", "claude", now) == 0
        claude.session(f"s{number}", LOGINS[now])
    assert claude.label("first") is label
    assert claude.label("s0") is OTHER[label]
    assert claude.label("s1") is label
    assert claude.label("s2") is OTHER[label]


@BOTH
def test_correcting_a_label_reaches_the_past_sessions_of_that_login(claude, label):
    claude.add("claude", label)
    claude.session("past", LOGINS[label])
    sign_in(claude.folder, "nnnnnnnn-new")
    claude.command("label", "claude", label)
    login = f"claude:{LOGINS[label]}"
    argv = ["account", "label", "--identity", login, OTHER[label]]

    assert main(argv) == 1  # not without a yes
    assert f"1 past session: {label} becomes {OTHER[label]}" in claude.questions[0]
    assert claude.label("past") is label

    claude.answer = True
    assert main(argv) == 0
    assert claude.label("past") is OTHER[label]


def test_past_sessions_of_a_login_without_a_label_are_asked_about(claude, home, store):
    """As after identities.json was lost."""
    claude.add("claude", Label.WORK)
    claude.session("past", LOGINS[Label.WORK])
    claude.command("remove", "claude")
    (store.state_folder / "identities.json").unlink()
    login = f"claude:{LOGINS[Label.WORK]}"
    assert main(["account", "label", "--identity", login, "personal"]) == 1
    assert len(claude.questions) == 1
    assert claude.label("past") is Label.WORK


def test_relabelling_an_account_whose_login_has_no_label_is_asked_about(claude, store):
    claude.add("claude", Label.WORK)
    claude.session("past")
    (store.state_folder / "identities.json").unlink()
    assert claude.command("label", "claude", Label.PERSONAL) == 1
    assert "account claude: work becomes personal" in claude.questions[0]
    assert claude.label("past") is Label.WORK


@pytest.mark.parametrize("signed_in", [True, False])
def test_an_account_that_never_had_a_login_keeps_its_past_too(claude, store, signed_in):
    claude.folder.mkdir()
    store.save_account(Account("claude", Tool.CLAUDE, Label.WORK, claude.folder))
    claude.session("past")
    if signed_in:
        sign_in(claude.folder, "nnnnnnnn-new")
    assert claude.command("label", "claude", Label.PERSONAL) == 1
    assert len(claude.questions) == 1
    if signed_in:
        claude.answer = True
        assert claude.command("label", "claude", Label.PERSONAL) == 0
    assert claude.label("past") is Label.WORK


def _damage(folder, how, locked):
    history = folder / "history.jsonl"
    if how == "locked":
        locked(history)
    elif how == "dangling":
        history.unlink()
        history.symlink_to(folder / "gone")
    else:
        folder.rename(folder.with_name("elsewhere"))


HOW = pytest.mark.parametrize(
    "how", [pytest.param("locked", marks=not_root), "dangling", "missing"]
)


@HOW
def test_a_switch_is_refused_if_the_history_cannot_be_read(
    claude, store, how, locked, capsys
):
    before = claude.add("claude", Label.PERSONAL)
    claude.session("past", LOGINS[Label.PERSONAL])
    sign_in(claude.folder, "nnnnnnnn-new")
    _damage(claude.folder, how, locked)
    capsys.readouterr()
    claude.answer = True

    assert claude.command("label", "claude", Label.WORK) == 1

    error = capsys.readouterr().err
    assert "prompt history of claude" in error and "nothing was changed" in error
    assert error.count("\n") == 1
    assert store.accounts() == {"claude": before}
    assert store.identities(Tool.CLAUDE) == {LOGINS[Label.PERSONAL]}


def _by_label(store, old, new):
    store.label_login(Tool.CLAUDE, new.identity, new.label, old)


@pytest.mark.parametrize(
    "change",
    [
        _by_label,
        lambda store, old, new: store.replace_account(old, new),
        lambda store, old, new: store.save_account(new),
    ],
)
def test_every_way_to_change_the_recorded_login_keeps_the_past(claude, store, change):
    old = claude.add("claude", Label.PERSONAL)
    claude.session("past", LOGINS[Label.PERSONAL])
    new = Account("claude", Tool.CLAUDE, Label.WORK, old.home, identity="new-login")
    change(store, old, new)
    assert store.accounts()["claude"] == new
    assert claude.label("past") is Label.PERSONAL


def test_recording_a_login_over_another_keeps_the_past(claude, store):
    old = claude.add("claude", Label.PERSONAL)
    claude.session("past")
    assert store.record_login(old, "new-login")
    assert claude.label("past") is Label.UNKNOWN


def test_a_first_login_changes_nothing(claude, store):
    claude.folder.mkdir()
    old = Account("claude", Tool.CLAUDE, Label.PERSONAL, claude.folder)
    store.save_account(old)
    claude.session("past")
    assert store.record_login(old, "new-login")
    assert claude.label("past") is Label.PERSONAL


# An account that goes


@BOTH
def test_a_removed_account_still_says_whose_its_sessions_were(claude, label, capsys):
    """The other account has the files, as both share a folder."""
    other = claude.home / ".claude-other"
    claude.add("mine", label)
    sign_in(other, LOGINS[OTHER[label]])
    (claude.folder / "projects").mkdir()
    (other / "projects").symlink_to(claude.folder / "projects")
    claude.add("other", OTHER[label], other)
    claude.session("mixed", LOGINS[OTHER[label]])
    claude.prompt("mixed", other)
    assert claude.label("mixed") is Label.WORK

    capsys.readouterr()
    assert claude.command("remove", "mine") == 0

    assert f"until now stay {label}" in capsys.readouterr().out
    assert claude.label("mixed") is Label.WORK


@HOW
def test_removing_an_account_with_an_unreadable_history_is_asked_about(
    claude, store, how, locked, capsys
):
    account = claude.add("claude", Label.WORK)
    claude.session("past")
    _damage(claude.folder, how, locked)

    assert claude.command("remove", "claude") == 1
    assert "cannot read the prompt history of claude" in claude.questions[0]
    assert store.accounts() == {"claude": account}

    claude.answer = True
    assert claude.command("remove", "claude") == 0
    assert store.accounts() == {}


@pytest.mark.parametrize("how", ["dangling", "missing"])
def test_a_history_that_went_away_makes_sessions_unknown(claude, how, locked):
    work = claude.home / ".claude-work"
    claude.add("personal", Label.PERSONAL)
    claude.add("work", Label.WORK, work)
    claude.session("mixed", LOGINS[Label.PERSONAL])
    claude.prompt("mixed", work)
    claude.session("plain", LOGINS[Label.PERSONAL])
    assert claude.label("mixed") is Label.WORK

    _damage(work, how, locked)

    assert claude.label("mixed") is Label.UNKNOWN
    assert claude.label("plain") is Label.UNKNOWN
    assert main(["continue", "personal"]) == 1 and claude.starts == []


def test_a_folder_without_a_history_is_a_new_account(claude):
    claude.add("personal", Label.PERSONAL)
    claude.add("work", Label.WORK, claude.home / ".claude-work")
    claude.session("plain", LOGINS[Label.PERSONAL])
    assert claude.label("plain") is Label.PERSONAL


# An account that comes


@BOTH
@pytest.mark.parametrize("moved", [False, True])
def test_an_account_added_over_an_old_folder_does_not_claim_its_past(
    claude, label, moved
):
    claude.add("old", label)
    claude.session("owned", LOGINS[label])
    claude.session("ownerless")
    claude.command("remove", "old")
    claude.session("between")  # by whom nobody knows
    folder = claude.home / ".claude-new" if moved else claude.folder
    if moved:
        claude.folder.rename(folder)

    claude.add("new", OTHER[label], folder)

    assert claude.label("owned") is label
    assert claude.label("ownerless") is not OTHER[label] or label is Label.WORK
    assert claude.label("between") is Label.UNKNOWN
    claude.session("after", folder=folder)
    assert claude.label("after") is OTHER[label]


def test_the_same_login_added_again_has_its_past_but_not_what_came_between(claude):
    claude.add("old", Label.PERSONAL)
    claude.session("past", LOGINS[Label.PERSONAL])
    claude.command("remove", "old")
    claude.session("between")
    claude.add("new", Label.PERSONAL)
    assert claude.label("past") is Label.PERSONAL
    assert claude.label("between") is Label.UNKNOWN


def test_a_copied_folder_does_not_claim_the_sessions_of_the_first(claude):
    claude.add("personal", Label.PERSONAL)
    claude.session("past", LOGINS[Label.PERSONAL])
    copy = claude.home / ".claude-copy"
    copy.mkdir()
    history = (claude.folder / "history.jsonl").read_bytes()
    (copy / "history.jsonl").write_bytes(history)

    claude.add("work", Label.WORK, copy)

    assert claude.label("past") is Label.PERSONAL
    claude.prompt("past", copy)
    assert claude.label("past") is Label.WORK


class Shared:
    """~/.claude, and ~/.claude-work made from it, before Cerberus knew either.

    "resumed" is a personal session that went on with the work login.
    """

    def __init__(self, claude, how, owned):
        self.claude, self.how = claude, how
        self.work = claude.home / ".claude-work"
        sign_in(claude.folder, LOGINS[Label.PERSONAL])
        sign_in(self.work, LOGINS[Label.WORK])
        for name in ("resumed", "plain"):
            claude.session(name, LOGINS[Label.PERSONAL] if owned else None)
        for name in ("projects", "plugins"):
            (claude.folder / name).mkdir(exist_ok=True)
            (self.work / name).symlink_to(claude.folder / name)
        history = claude.folder / "history.jsonl"
        if how == "link":
            (self.work / history.name).symlink_to(history)
        else:
            (self.work / history.name).write_bytes(history.read_bytes())
        claude.prompt("resumed", self.work)
        claude.session("later", LOGINS[Label.PERSONAL] if owned else None)
        claude.session("job", LOGINS[Label.WORK] if owned else None, self.work)

    def add(self, name):
        work = name == "work"
        label = Label.WORK if work else Label.PERSONAL
        folder = self.work if work else self.claude.folder
        assert self.claude.command("add", name, label, folder) == 0

    def assert_nothing_opens_unasked(self, no_claude):
        claude, store = self.claude, self.claude.store
        for name in ("resumed", "job"):
            assert claude.label(name) is not Label.PERSONAL
            path = next(claude.folder.glob(f"projects/*/{name}.jsonl"))
            os.utime(path, (time.time() + 60,) * 2)
            claude.questions.clear()
            assert main(["continue", "personal"]) == 1
            assert len(claude.questions) == 1 and claude.starts == []
            os.utime(path, (1, 1))
        personal, work = (store.accounts()[name] for name in ("personal", "work"))
        plan = make_plan(SessionIndex(store), personal, work)
        listed = (*plan.copy, *plan.ask, *plan.from_work, *plan.unknown)
        assert {"resumed", "job"} <= {session.id for session in listed}


SHARED = pytest.mark.parametrize("how", ["copy", "link"])
OWNED = pytest.mark.parametrize("owned", [True, False])


@SHARED
@OWNED
@pytest.mark.parametrize("order", [("personal", "work"), ("work", "personal")])
def test_a_shared_history_keeps_what_was_done_at_work(
    claude, no_claude, how, owned, order
):
    shared = Shared(claude, how, owned)
    for name in order:
        shared.add(name)
    assert claude.label("resumed") is Label.WORK
    assert claude.label("job") is Label.WORK
    shared.assert_nothing_opens_unasked(no_claude)
    if how == "copy" and (owned or order[0] == "work"):
        # Prompted on personal only, and after the copy was made.
        assert claude.label("later") is Label.PERSONAL
    if how == "copy" and order[0] == "personal" and owned:
        assert claude.label("plain") is Label.PERSONAL


@SHARED
@OWNED
@pytest.mark.parametrize("first", ["personal", "work"])
def test_a_history_shared_with_an_account_that_has_gone_does_too(
    claude, no_claude, how, owned, first
):
    shared = Shared(claude, how, owned)
    shared.add(first)
    assert claude.command("remove", first) == 0
    before = {name: claude.label(name) for name in ("resumed", "plain", "job")}
    shared.add("work" if first == "personal" else "personal")
    for name, label in before.items():
        if label is not Label.PERSONAL:
            assert claude.label(name) is not Label.PERSONAL
    if before["plain"] is Label.PERSONAL:
        assert claude.label("plain") is not Label.WORK
    shared.add(first)
    shared.assert_nothing_opens_unasked(no_claude)


def test_a_copy_does_not_claim_what_went_on_before_the_first_was_removed(claude):
    claude.add("personal", Label.PERSONAL)
    work = claude.home / ".claude-work"
    sign_in(work, LOGINS[Label.WORK])
    claude.session("plain", LOGINS[Label.PERSONAL])
    claude.prompt("plain", work, time.time() - 60)  # as if copied then
    claude.session("job", folder=work)
    claude.command("remove", "personal")
    claude.add("work", Label.WORK, work)
    assert claude.label("plain") is Label.UNKNOWN
    assert claude.label("job") is Label.WORK


def test_a_prompt_that_was_not_shared_counts_even_if_others_are_later(claude):
    """The copy was brought up to date from the first with a merge."""
    claude.add("personal", Label.PERSONAL)
    work = claude.home / ".claude-work"
    sign_in(work, LOGINS[Label.WORK])
    now = time.time()
    claude.session("resumed", LOGINS[Label.PERSONAL], when=now - 30)
    claude.session("last", LOGINS[Label.PERSONAL], when=now - 10)
    claude.prompt("resumed", work, now - 30)
    claude.prompt("resumed", work, now - 20)
    claude.prompt("last", work, now - 10)
    claude.add("work", Label.WORK, work)
    assert claude.label("resumed") is Label.WORK
    assert claude.label("last") is Label.PERSONAL


def test_accounts_that_share_one_history_both_count_after_a_switch(claude):
    work = claude.home / ".claude-work"
    claude.add("personal", Label.PERSONAL)
    claude.add("work", Label.WORK, work)
    claude.session("shared", LOGINS[Label.PERSONAL])
    (work / "history.jsonl").symlink_to(claude.folder / "history.jsonl")
    assert claude.label("shared") is Label.WORK
    sign_in(claude.folder, "nnnnnnnn-new")
    claude.command("label", "personal", Label.PERSONAL)
    assert claude.label("shared") is Label.WORK


def test_a_folder_that_may_be_a_missing_accounts_is_asked_about(claude, store):
    claude.add("old", Label.PERSONAL)
    claude.session("past", LOGINS[Label.PERSONAL])
    moved = claude.home / ".claude-moved"
    claude.folder.rename(moved)
    sign_in(moved, LOGINS[Label.WORK])

    assert claude.command("add", "new", Label.WORK, moved) == 1

    [question] = claude.questions
    assert "history of old cannot be read" in question
    assert set(store.accounts()) == {"old"}
    # Without past sessions there is nothing to ask about.
    claude.add("fresh", Label.WORK, claude.home / ".claude-fresh")


def test_an_unreadable_history_is_not_added(claude, store, capsys):
    sign_in(claude.folder, LOGINS[Label.WORK])
    (claude.folder / "history.jsonl").symlink_to(claude.folder / "gone")
    assert claude.command("add", "new", Label.WORK, claude.folder) == 1
    assert "prompt history of new" in capsys.readouterr().err
    assert store.accounts() == {}


# The record


@pytest.mark.parametrize(
    "content",
    [
        "{",
        '{"version": 1, "uses": 1}',
        '{"version": 1, "uses": [{}]}',
        (
            '{"version": 1, "uses": [{"folder": "/a", "identity": null, "label": "x",'
            ' "until": 1, "prompts": {}}]}'
        ),
        (
            '{"version": 1, "uses": [{"folder": "/a", "identity": null, "label": "work",'
            ' "until": 1, "prompts": {"s": "x"}}]}'
        ),
    ],
)
def test_a_damaged_record_is_reported(store, content):
    store.state_folder.mkdir(parents=True)
    (store.state_folder / "past-uses.json").write_text(content)
    with pytest.raises(StoreError, match=r"past-uses\.json") as error:
        store.past_uses()
    text = str(error.value)
    assert "whose past sessions are" in text
    assert "Do not delete it" in text and "backup" in text
    assert len(store.problems()) == 1


def test_the_record_is_private_and_names_no_prompt(claude, store):
    claude.add("claude", Label.WORK)
    claude.session("past")
    claude.command("remove", "claude")
    path = store.state_folder / "past-uses.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert "Hi" not in path.read_text()


# In every order


class Orders:
    """Runs steps, and checks after each that no label moved unasked."""

    def __init__(self, claude, label):
        self.claude, self.label, self.signed_in = claude, label, label
        self.places = [claude.folder, claude.home / ".claude-moved"]
        self.made, self.seen = {}, {}

    @property
    def accounts(self):
        return self.claude.store.accounts()

    def login(self):
        self.signed_in = OTHER[self.signed_in]
        sign_in(self.claude.folder, LOGINS[self.signed_in])

    def relabel(self):
        self.label = OTHER[self.label]
        self.claude.command("label", "claude", self.label)

    def move(self):
        self.claude.command("remove", "claude")
        old, new = self.places
        old.rename(new)
        self.places.reverse()
        self.claude.folder = new
        sign_in(new, LOGINS[self.signed_in])
        self.claude.command("add", "claude", self.label, new)

    def register(self):
        self.label = OTHER[self.label]
        self.claude.command("remove", "claude")
        self.claude.command("add", "claude", self.label, self.claude.folder)

    def use(self, number):
        """A session of whoever is signed in, with and without its owner."""
        for name, owner in ((f"o{number}", LOGINS[self.signed_in]), (f"n{number}", "")):
            self.claude.session(name, owner)
            self.made[name] = self.signed_in

    def look(self):
        return {name: self.claude.label(name) for name in self.made}

    def check(self, before, asked):
        now = self.look()
        if not asked:
            for name, label in before.items():
                moved = (label, now[name])
                assert now[name] is not Label.PERSONAL or label is now[name], moved
                assert moved != (Label.PERSONAL, Label.WORK), name
        self.go_on()

    def go_on(self):
        """`continue` opens nothing of one kind on the other without a question."""
        label = self.claude.store.identity_label
        if "claude" not in self.accounts:
            return
        self.claude.questions.clear()
        self.claude.starts.clear()
        main(["continue", "claude"])
        for argv in self.claude.starts:
            if "--resume" in argv and not self.claude.questions:
                ran, now = LOGINS[self.made[argv[-1]]], LOGINS[self.signed_in]
                assert label(Tool.CLAUDE, ran) is label(Tool.CLAUDE, now)


@BOTH
@pytest.mark.parametrize("answer", [False, True])
@pytest.mark.parametrize(
    "order", list(permutations(("login", "relabel", "move", "register"))), ids="-".join
)
def test_in_no_order_does_a_label_move_without_a_question(claude, label, answer, order):
    claude.add("claude", label)
    # Both logins are known, each by its own label.
    claude.store.set_identity_label(Tool.CLAUDE, LOGINS[OTHER[label]], OTHER[label])
    claude.answer = answer
    orders = Orders(claude, label)
    orders.use(0)
    for number, step in enumerate((*order, *order), 1):
        before = orders.look()
        claude.questions.clear()
        getattr(orders, step)()
        orders.check(before, asked=bool(claude.questions))
        orders.use(number)
