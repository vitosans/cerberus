import json
import os
import signal
import subprocess
import sys
import time

import pytest
from fakes import (
    agy_database,
    agy_transcript,
    codex_meta,
    codex_server,
    codex_sign_in,
    codex_user,
    fake_tool,
    not_root,
    write_records,
)
from screen import Running, char_width

from cerberus import cli, launch
from cerberus.adapters import ADAPTERS
from cerberus.adapters.claude import project_dir_name
from cerberus.cli import main
from cerberus.marks import Color, Look
from cerberus.models import Account, Label, Session, Tool
from cerberus.session_list import Row, State, on_key, render
from cerberus.sessions import SessionIndex

HOSTILE = "a\x1b[2Jb\nc\u202e me@secret.example " + "漢字" * 60
STARTED = """
import termios
cooked = os.isatty(0) and bool(termios.tcgetattr(0)[3] & termios.ICANON)
print('STARTED', sys.argv[1:], 'cooked' if cooked else 'raw')
"""


@pytest.fixture(autouse=True)
def tools(home, monkeypatch, system):
    """Only fake tools, and what the fake ones need."""
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")
    monkeypatch.delenv("NO_COLOR", raising=False)
    for adapter in ADAPTERS.values():
        for name in adapter.scrub:
            monkeypatch.delenv(name, raising=False)
    for name in ("claude", "codex", "agy"):
        fake_tool(home, name, STARTED)


@pytest.fixture(autouse=True)
def folder(home, monkeypatch):
    path = home / "project"
    path.mkdir()
    monkeypatch.chdir(path)
    return path


def sign_in(account, identity):
    login = {"oauthAccount": {"accountUuid": identity}}
    (account.home / ".claude.json").write_text(json.dumps(login))


def add(home, store, name, label):
    place = home / f".{name}"
    place.mkdir()
    account = Account(name, Tool.CLAUDE, label, place, identity=f"id-{name}")
    sign_in(account, account.identity)
    store.set_identity_label(Tool.CLAUDE, account.identity, label)
    store.save_account(account)
    return account


@pytest.fixture
def work(home, store):
    return add(home, store, "claude-work", Label.WORK)


@pytest.fixture
def personal(home, store):
    account = add(home, store, "claude-home", Label.PERSONAL)
    store.set_default(account.name)
    return account


def write(account, folder, session_id, owner, *, age=0, title="secret plan"):
    path = write_records(
        account.home / "projects" / project_dir_name(folder) / f"{session_id}.jsonl",
        {"type": "session-owner", "accountUuid": owner},
        {"type": "user", "cwd": str(folder), "message": {"content": title}},
    )
    when = time.time() - age
    os.utime(path, (when, when))
    return path


@pytest.fixture
def mixed(work, personal, folder):
    """On the personal account, newest first: home, office and stranger."""
    write(personal, folder, "stranger", "someone", age=3 * 86400, title="Whose")
    write(personal, folder, "home", personal.identity, age=300, title="Garden")
    write(personal, folder, "office", work.identity, age=7200, title="Budget")


@pytest.fixture
def launch_list(folder):
    running = []

    def launch_list(*argv, setup="", **options):
        argv = ("sessions", *argv)
        running.append(Running(folder, setup, argv=argv, **options))
        return running[-1]

    yield launch_list
    for each in running:
        each.close()


@pytest.fixture
def never_started(monkeypatch):
    def start(*args, **options):
        raise AssertionError("a tool was started")

    monkeypatch.setattr(cli, "start", start)


def listed(capsys, *argv):
    assert main(["sessions", *argv, "--json"]) == 0
    return json.loads(capsys.readouterr().out)


def resumed(home):
    """What the fake tool was started with, or None."""
    log = home / "claude.json"
    return json.loads(log.read_text())["args"] if log.exists() else None


# What is listed


def test_json_lists_newest_first_with_content_labels(mixed, never_started, capsys):
    rows = listed(capsys)
    assert [(r["id"], r["label"], r["title"]) for r in rows] == [
        ("home", "personal", "Garden"),
        ("office", "work", "Budget"),
        ("stranger", "unknown", "Whose"),
    ]
    assert all(set(r) == {"id", "tool", "updated", "label", "title"} for r in rows)
    assert {r["tool"] for r in rows} == {"claude"}
    assert rows[0]["updated"] == pytest.approx(time.time() - 300, abs=60)


def test_plain_output_has_a_line_for_each_session(mixed, never_started, capsys):
    assert main(["sessions"]) == 0
    assert [line.split() for line in capsys.readouterr().out.splitlines()] == [
        ["home", "5m", "personal", "Garden"],
        ["office", "2h", "work", "Budget"],
        ["stranger", "3d", "unknown", "Whose"],
    ]


def test_the_account_is_named_pinned_or_the_default(
    work, personal, store, folder, capsys
):
    write(work, folder, "w", work.identity)
    write(personal, folder, "p", personal.identity)
    assert [r["id"] for r in listed(capsys)] == ["p"]
    store.pin(folder, work.name)
    assert [r["id"] for r in listed(capsys)] == ["w"]
    assert [r["id"] for r in listed(capsys, personal.name)] == ["p"]


def test_a_folder_with_a_colliding_name_is_left_out(
    personal, home, monkeypatch, capsys
):
    here, other = home / "a" / "b-c", home / "a" / "b" / "c"
    here.mkdir(parents=True)
    monkeypatch.chdir(here)
    write(personal, here, "ours", personal.identity)
    write(personal, other, "theirs", personal.identity)
    assert [r["id"] for r in listed(capsys)] == ["ours"]


def test_agy_sessions_have_the_label_of_the_account(store, home, folder, capsys):
    place = home / ".gemini" / "antigravity-cli"
    store.save_account(Account("agy", Tool.AGY, Label.PERSONAL, place))
    row = ("g1", "title", "2026-12-25 23:03:43+00:00", f'["file://{folder}"]')
    agy_database(place, row)
    agy_transcript(place, "g1", "hello")
    (only,) = listed(capsys, "agy")
    assert (only["id"], only["tool"], only["label"]) == ("g1", "agy", "personal")


def test_printed_titles_are_one_clean_line(personal, folder, capsys):
    write(personal, folder, "s1", personal.identity, title=HOSTILE)
    (only,) = listed(capsys)
    assert main(["sessions"]) == 0
    (line,) = capsys.readouterr().out.splitlines()
    for text in (only["title"], line):
        assert not set(text) & set("\x1b\n\u202e")
        assert "secret.example" not in text and "漢字" in text


def test_without_sessions_says_how_to_start_one(personal, never_started, capsys):
    assert main(["sessions"]) == 0
    text = capsys.readouterr().out
    assert text.count("\n") == 1 and f"cerberus run {personal.name}" in text
    assert listed(capsys) == []


@not_root
def test_an_unreadable_folder_is_one_line(personal, folder, locked, capsys):
    locked(write(personal, folder, "s1", personal.identity).parent)
    assert main(["sessions"]) == 1
    output = capsys.readouterr()
    assert output.out == "" and output.err.count("\n") == 1
    assert "cannot list the sessions of claude-home" in output.err


@pytest.mark.parametrize("name", ["accounts.json", "identities.json"])
def test_a_damaged_store_is_one_line(mixed, home, store, capsys, name):
    config = home / ".config" / "cerberus"
    place = config if name == "accounts.json" else store.state_folder
    (place / name).write_text("{")
    assert main(["sessions"]) == 1
    output = capsys.readouterr()
    assert output.out == "" and output.err.count("\n") == 1
    assert "cannot read" in output.err


def test_a_reader_that_stops_early_is_no_error(personal, folder):
    for number in range(700):
        title = f"{number} " + "word " * 30
        write(personal, folder, f"s{number}", personal.identity, title=title)
    code = "import sys; from cerberus.cli import main; sys.exit(main(['sessions']))"
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=folder,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    process.stdout.readline()
    process.stdout.close()
    assert process.stderr.read() == b""
    process.stderr.close()
    assert process.wait(15) == 0


def test_arguments_after_dashes_are_refused_and_help_names_it(personal, capsys):
    assert main(["sessions", "--", "--resume", "x"]) == 2
    assert main(["--help"]) == 0
    assert "sessions" in capsys.readouterr().out


# Drawing


def row(number, label=Label.WORK, title=None):
    title = f"title {number}" if title is None else title
    session = Session(
        f"s{number}", Tool.CLAUDE, "/invented", None, title, 1000 - 60 * number, 1
    )
    return Row(session, label)


def state(*rows, selected=0, label=Label.WORK):
    account = Account("claude-work", Tool.CLAUDE, Label.WORK, "/invented")
    return State(rows, account, label, "~/project", selected)


@pytest.mark.parametrize(("up", "down"), [("up", "down"), ("k", "j")])
def test_moves_wrap_like_the_account_list(up, down):
    three = state(*map(row, range(3)))
    assert on_key(three, down).selected == 1
    assert on_key(three, up).selected == 2
    assert on_key(on_key(three, up), down).selected == 0
    assert on_key(three, "x") == three


def test_render_at_80_columns():
    rows = (
        row(0),
        row(1, Label.PERSONAL),
        row(120, Label.UNKNOWN),
    )
    assert render(state(*rows, selected=1), 79, 24, now=1000) == [
        "cerberus ─ claude-work (work) ─ ~/project",
        "",
        "   0m  work        title 0",
        " ▸ 1m  personal  ! title 1",
        "   2h  unknown   ! title 120",
        "",
        " ! work/personal differs or is unknown",
        " ↑↓ choose  ⏎ resume  h hand off  q quit",
    ]


def test_nothing_is_marked_if_every_label_matches():
    assert "!" not in "\n".join(render(state(row(0), row(1)), 79, 24, now=1000))


def test_every_row_is_marked_if_the_account_has_no_label():
    rows = tuple(row(n, label) for n, label in enumerate(Label))
    lines = render(state(*rows, label=Label.UNKNOWN), 79, 24, now=1000)
    assert "claude-work (unlabelled)" in lines[0]
    assert all(" ! title" in line for line in lines[2:5])


@pytest.mark.parametrize("width", [1, 3, 20, 40, 79, 200])
@pytest.mark.parametrize("color", [Color.NONE, Color.INDEXED])
def test_render_never_exceeds_width(width, color):
    rows = tuple(row(n, label, HOSTILE) for n, label in enumerate(Label))
    for line in render(state(*rows, selected=1), width, 24, now=1000, look=Look(color)):
        line = line.removeprefix("\x1b[1;36m").removesuffix("\x1b[0m")
        assert not set(line) & set("\x1b\n\u202e")
        assert "secret.example" not in line
        assert sum(map(char_width, line)) <= width


@pytest.mark.parametrize("height", range(1, 16))
@pytest.mark.parametrize("selected", [0, 1, 14, 28, 29])
def test_the_selected_row_is_visible_at_any_height(height, selected):
    rows = tuple(row(n, Label.PERSONAL) for n in range(30))
    lines = render(state(*rows, selected=selected), 79, height, now=1000)
    assert len(lines) <= height
    marked = [line for line in lines if "▸" in line]
    assert len(marked) == 1 and marked[0].endswith(f"title {selected}")


# On a terminal of its own


def assert_nothing_happened(running, home):
    running.assert_restored()
    assert running.screen.everything == "$ cerberus"
    assert resumed(home) is None


def test_the_list_says_whose_it_is_and_what_will_ask(mixed, launch_list):
    text = launch_list().until("q quit")
    lines = text.splitlines()
    assert "claude-home (personal)" in lines[1] and "~/project" in lines[1]
    assert "▸" in lines[3] and "Garden" in lines[3] and "!" not in lines[3]
    assert "! Budget" in lines[4] and "! Whose" in lines[5]


def test_enter_resumes_a_session_of_the_same_label_without_asking(
    mixed, personal, folder, launch_list
):
    write(personal, folder, "older", personal.identity, age=9000, title="Older")
    running = launch_list()
    running.selected("5m")
    running.type("jj")
    running.until(lambda screen: "▸ 2h  personal    Older" in screen.text)
    running.type("\r")
    assert running.ends() == 0, running.screen.everything
    assert running.screen.everything == (
        "$ cerberus\nSTARTED ['--resume', 'older'] cooked"
    )
    running.assert_restored()


def test_a_no_starts_nothing(mixed, home, store, launch_list):
    running = launch_list()
    running.selected("5m")
    # The y typed too early must not answer a question that was not shown yet.
    running.type("j\ry\n")
    text = running.until("[N]o")
    assert "work → personal" in text and "Session title: Budget" in text
    running.type("n\n")
    assert running.ends() == 1
    assert "Not started." in running.screen.text
    assert resumed(home) is None
    running.assert_restored()


def test_a_yes_resumes_that_session_and_is_remembered(mixed, home, store, launch_list):
    running = launch_list()
    running.selected("5m")
    running.type("j\r")
    running.until("[N]o")
    running.type("y\n")
    assert running.ends() == 0, running.screen.everything
    assert resumed(home) == ["--resume", "office"]
    crossings = (store.state_folder / "crossings.jsonl").read_text().splitlines()
    assert [json.loads(line)["session"] for line in crossings] == ["office"]
    (home / "claude.json").unlink()
    again = launch_list()
    again.selected("5m")
    again.type("j\r")
    assert again.ends() == 0
    assert "[N]o" not in again.screen.everything
    assert resumed(home) == ["--resume", "office"]


def test_what_changed_while_the_list_was_open_is_seen(
    mixed, work, personal, folder, home, launch_list
):
    running = launch_list()
    running.selected("5m")
    write(personal, folder, "home", work.identity, title="Garden")
    running.type("\r")
    assert "work → personal" in running.until("[N]o")
    running.type("n\n")
    assert running.ends() == 1
    assert resumed(home) is None


def test_a_login_that_changed_while_the_list_was_open_is_seen(
    mixed, work, personal, home, launch_list
):
    running = launch_list()
    running.selected("5m")
    sign_in(personal, work.identity)
    running.type("\r")
    assert "personal → work" in running.until("[N]o")
    running.type("n\n")
    assert running.ends() == 1
    assert resumed(home) is None


def test_a_session_that_is_gone_starts_nothing(
    mixed, personal, folder, home, launch_list
):
    running = launch_list()
    running.selected("5m")
    (personal.home / "projects" / project_dir_name(folder) / "home.jsonl").unlink()
    running.type("\r")
    assert running.ends() == 1
    assert "no longer" in running.screen.text
    assert resumed(home) is None


def test_a_missing_tool_is_one_line(mixed, home, launch_list):
    (home / "bin" / "claude").unlink()
    running = launch_list(PATH=str(home / "bin"))
    running.selected("5m")
    running.type("\r")
    assert running.ends() == 127
    assert "claude is not installed" in running.screen.text
    running.assert_restored()


@pytest.mark.parametrize("key", ["q", "\x1b"])
def test_q_and_escape_quit(mixed, home, launch_list, key):
    running = launch_list()
    running.until("q quit")
    running.type(key)
    assert running.ends() == 0, running.screen.everything
    assert_nothing_happened(running, home)


@pytest.mark.parametrize("signum", [None, signal.SIGINT])
def test_ctrl_c_ends_it(mixed, home, launch_list, signum):
    running = launch_list()
    running.until("q quit")
    if signum is None:
        running.type("\x03")
    else:
        running.process.send_signal(signum)
    assert running.ends() == 130
    assert_nothing_happened(running, home)


def test_more_sessions_than_lines_scroll(personal, folder, home, launch_list):
    for n in range(30):
        write(personal, folder, f"s{n}", personal.identity, age=n * 60, title=f"t{n}.")
    running = launch_list(lines=9)
    for keys, number in (("", 0), ("k", 29), ("k" * 12, 17), ("j", 18)):
        running.type(keys)
        running.until(
            lambda s, n=number: any("▸" in x and f" t{n}." in x for x in s.shown)
        )
    running.resize(50, 4)
    running.until(lambda s: any("▸" in x and " t18." in x for x in s.shown))
    running.type("\r")
    assert running.ends() == 0, running.screen.everything
    assert resumed(home) == ["--resume", "s18"]


def test_draws_in_place_and_never_wraps(personal, folder, home, launch_list):
    write(personal, folder, "s1", personal.identity, title=HOSTILE)
    running = launch_list(columns=40)
    running.until("q quit")
    running.type("q")
    assert running.ends() == 0, running.screen.everything
    assert running.screen.wraps == 0 and b"\x1b[?1049h" not in running.output
    assert_nothing_happened(running, home)


@pytest.mark.parametrize("no_color", ["", "1"])
def test_no_color_is_honoured(mixed, launch_list, no_color):
    running = launch_list(NO_COLOR=no_color)
    running.until("q quit")
    assert (b"\x1b[1;36m" in running.output) is not bool(no_color)


@pytest.mark.parametrize(
    "plain", ["dumb terminal", "stdin is no terminal", "stdout is no terminal"]
)
def test_only_a_whole_terminal_gets_the_list(mixed, home, launch_list, plain):
    setup, env = "", {}
    if plain == "dumb terminal":
        env = {"TERM": "dumb"}
    elif plain == "stdin is no terminal":
        setup = "sys.stdin = open(os.devnull)"
    else:
        setup = f"sys.stdout = open({str(home / 'out')!r}, 'w')"
    running = launch_list(setup=setup, **env)
    assert running.ends() == 0, running.screen.everything
    file = home / "out"
    text = file.read_text() if file.exists() else running.screen.everything
    assert "q quit" not in text and "\x1b" not in text
    assert "office" in text and "Budget" in text
    assert resumed(home) is None


def test_json_on_a_terminal_starts_nothing(mixed, home, launch_list):
    running = launch_list("--json", columns=300)
    assert running.ends() == 0, running.screen.everything
    text = running.screen.everything.removeprefix("$ cerberus\n")
    assert len(json.loads(text)) == 3
    assert resumed(home) is None


@pytest.mark.parametrize("encoding", ["utf-8", "ascii"])
def test_plain_lines_fit_a_terminal(personal, folder, launch_list, encoding):
    write(personal, folder, "s1", personal.identity, title=HOSTILE)
    running = launch_list(
        TERM="dumb", columns=40, PYTHONIOENCODING=encoding, PYTHONUTF8="0"
    )
    assert running.ends() == 0, running.screen.everything
    assert running.screen.wraps == 0
    assert len(running.screen.everything.splitlines()) == 2


def test_without_sessions_a_terminal_gets_one_line(personal, home, launch_list):
    running = launch_list()
    assert running.ends() == 0, running.screen.everything
    assert "cerberus run claude-home" in running.screen.text
    assert resumed(home) is None


# One way to start


def test_continue_and_sessions_start_through_the_same_function(
    mixed, personal, monkeypatch
):
    calls = []

    def resume(account, args, cwd, store, wanted=None):
        calls.append((account.name, wanted and wanted.id))
        return 0

    monkeypatch.setattr(cli, "_resume", resume)
    chosen = Session("office", Tool.CLAUDE, "/invented", None, "", 0, 1)
    monkeypatch.setattr(cli, "choose_session", lambda *args: chosen)
    assert main(["continue"]) == 0
    assert main(["sessions"]) == 0
    assert calls == [("claude-home", None), ("claude-home", "office")]


def test_a_chosen_session_is_not_told_about_newer_ones(
    mixed, work, personal, folder, monkeypatch, capsys
):
    write(work, folder, "newer", work.identity)
    monkeypatch.setitem(launch.start.__kwdefaults__, "exec_", lambda *args: None)
    monkeypatch.setattr(
        cli,
        "choose_session",
        lambda account, _, store, cwd: SessionIndex(store).list(account, cwd)[0],
    )
    assert main(["sessions"]) == 0
    assert capsys.readouterr().err == ""


def test_a_no_to_a_chosen_session_suggests_no_other(
    mixed, personal, folder, monkeypatch, capsys
):
    write(personal, folder, "older", personal.identity, age=9000)
    monkeypatch.setattr(
        cli,
        "choose_session",
        lambda account, _, store, cwd: SessionIndex(store).list(account, cwd)[1],
    )
    assert main(["sessions"]) == 1
    assert capsys.readouterr().err == "Not started.\n"


def test_titles_kept_by_an_older_version_are_read_again(
    personal, folder, store, capsys
):
    write(personal, folder, "s1", personal.identity, title="Garden")
    listed(capsys)
    cache = store.state_folder / "sessions.json"
    text = cache.read_text().replace("Garden", "jane.doe@secret.")
    cache.write_text(json.dumps({**json.loads(text), "version": 4}))
    assert [r["title"] for r in listed(capsys)] == ["Garden"]


# Codex, whose IDs come from inside the files


@pytest.fixture
def codex(home, store):
    """Personal, with a login that only codex itself can tell."""
    account = Account(
        "codex-home", Tool.CODEX, Label.PERSONAL, home / ".codex", identity="id-codex"
    )
    script = codex_server(home) + "    sys.exit()\n" + STARTED
    fake_tool(home, "codex", script)
    codex_sign_in(account.home, account.identity)
    store.set_identity_label(Tool.CODEX, account.identity, Label.PERSONAL)
    store.set_identity_label(Tool.CODEX, "id-office", Label.WORK)
    store.save_account(account)
    store.set_default(account.name)
    return account


def rollout(account, folder, name, session_id, owner, *, age, title):
    file = f"rollout-2026-12-25T10-00-00-{name}.jsonl"
    path = write_records(
        account.home / "sessions" / "2026" / "12" / "25" / file,
        codex_meta(session_id, str(folder), owner),
        codex_user(title),
    )
    when = time.time() - age
    os.utime(path, (when, when))


def test_a_codex_session_is_listed_and_resumed(codex, folder, home, launch_list):
    rollout(codex, folder, "a", "c-new", codex.identity, age=300, title="Garden")
    rollout(codex, folder, "b", "c-old", codex.identity, age=7200, title="Kitchen")
    running = launch_list()
    text = running.until("q quit")
    assert "codex-home (personal, login checked on resume)" in text
    running.selected("5m")
    running.type("j\r")
    assert running.ends() == 0, running.screen.everything
    assert "STARTED ['resume', 'c-old'] cooked" in running.screen.everything


@pytest.mark.parametrize("work_age", [0, 600])
def test_every_copy_of_a_session_counts_as_work_if_one_is(
    codex, folder, home, launch_list, capsys, work_age
):
    rollout(codex, folder, "a", "same", "id-office", age=work_age, title="Budget")
    rollout(codex, folder, "b", "same", codex.identity, age=300, title="Garden")
    rollout(codex, folder, "c", "other", codex.identity, age=900, title="Kitchen")
    labels = {(r["title"], r["label"]) for r in listed(capsys)}
    assert labels == {("Budget", "work"), ("Garden", "work"), ("Kitchen", "personal")}
    running = launch_list()
    text = running.until("q quit")
    assert "! Budget" in text and "! Garden" in text and "! Kitchen" not in text
    running.type("j\r" if work_age == 0 else "\r")
    text = running.until("[N]o")
    assert "work → personal" in text and "Session title: Garden" in text
    running.type("n\n")
    assert running.ends() == 1
    assert "STARTED" not in running.screen.everything


def test_a_copy_that_says_nothing_makes_the_others_unknown(
    codex, folder, capsys, monkeypatch
):
    rollout(codex, folder, "a", "same", "id-nobody", age=0, title="Whose")
    rollout(codex, folder, "b", "same", codex.identity, age=300, title="Garden")
    assert [r["label"] for r in listed(capsys)] == ["unknown", "unknown"]


# In a folder pinned to the other label


def test_the_pin_is_asked_about_too(mixed, work, store, folder, home, launch_list):
    store.pin(folder, work.name)
    running = launch_list("claude-home")
    running.selected("5m")
    running.type("\r")
    text = running.until("[N]o").replace("\n", "")
    assert "is pinned to claude-work (work)" in text and "→" not in text
    running.type("n\n")
    assert running.ends() == 1
    assert resumed(home) is None


# Without a standard output


@pytest.mark.parametrize("options", ["", "--json"])
def test_a_closed_output_is_one_line(mixed, folder, options):
    code = "import sys; from cerberus.cli import main; sys.exit(main())"
    done = subprocess.run(
        ["/bin/sh", "-c", f'"$0" -c "$1" sessions {options} >&-', sys.executable, code],
        cwd=folder,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert done.returncode == 1
    assert done.stderr == "cannot list the sessions: standard output is closed\n"


@pytest.mark.parametrize("command", ["account list", "doctor", "usage", "pin"])
def test_other_commands_do_not_break_on_a_closed_output(mixed, folder, command):
    code = "import sys; from cerberus.cli import main; sys.exit(main())"
    done = subprocess.run(
        ["/bin/sh", "-c", f'"$0" -c "$1" {command} >&-', sys.executable, code],
        cwd=folder,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    assert "Traceback" not in done.stderr and "Error" not in done.stderr
