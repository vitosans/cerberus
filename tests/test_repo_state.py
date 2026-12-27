import json
import os
import shlex
import shutil
import subprocess
import time
import tracemalloc
from pathlib import Path

import pytest
from fakes import assert_stops, fake_tool, read_pids

from cerberus import repo_place
from cerberus import repo_state as repo_state_module
from cerberus.redact import ADDRESS, HIDDEN
from cerberus.repo_state import RepoState, Unreadable, repo_state

# Invented, and put together here so that no scanner takes it for a real one.
SECRET = "ghp_" + "a1B2c3D4e5F6" * 3
EMAIL = "someone@secret.example"


@pytest.fixture(autouse=True)
def private_git(home, monkeypatch):
    """Without the machine's own configuration, and away from its home."""
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(home))


def git(folder, *args):
    who = ("-c", "user.name=Invented", "-c", "user.email=invented@example.com")
    command = ("git", "-C", folder, *who, *args)
    subprocess.run(command, check=True, capture_output=True)


def commit(folder, subject):
    git(folder, "commit", "--allow-empty", "-m", subject)


@pytest.fixture
def repo(home):
    folder = home / "repo"
    folder.mkdir()
    git(folder, "init", "-b", "main")
    return folder


@pytest.fixture
def followed(home, repo):
    """The repository, 2 ahead of and 1 behind another one that it follows."""
    commit(repo, "first")
    other = home / "other"
    git(home, "clone", repo, other)
    commit(repo, "theirs")
    git(other, "fetch")
    commit(other, "second")
    commit(other, "third")
    return other


def test_a_branch_that_follows_another(followed):
    (followed / "new").touch()

    state = repo_state(followed)

    assert state.commits[0][:7].isalnum()
    subjects = [line.partition(" ")[2] for line in state.commits]
    assert subjects == ["third", "second", "first"]
    expected = RepoState("main", "origin/main", 2, 1, ("? new",), 0, state.commits)
    assert state == expected


def test_a_branch_that_follows_none(repo):
    commit(repo, "first")

    state = repo_state(repo)

    assert (state.branch, state.upstream) == ("main", None)
    assert (state.ahead, state.behind) == (None, None)


def test_an_upstream_that_is_gone(followed):
    git(followed, "update-ref", "-d", "refs/remotes/origin/main")

    state = repo_state(followed)

    assert state.upstream == "origin/main"
    assert (state.ahead, state.behind) == (None, None)


def test_a_detached_head(repo):
    commit(repo, "first")
    git(repo, "checkout", "--detach")

    state = repo_state(repo)

    assert state.branch is None
    assert len(state.commits) == 1


def test_no_commits(repo):
    assert repo_state(repo) == RepoState("main", None, None, None, (), 0, ())


def test_the_last_eight_commits(repo):
    for number in range(10):
        commit(repo, f"number {number}")

    commits = repo_state(repo).commits

    assert [line[-1] for line in commits] == list("98765432")


def test_kinds_of_change(repo):
    for name in ("changed", "gone", "moved", "staged"):
        (repo / name).write_text(f"{name}\n" * 9)
    git(repo, "add", ".")
    commit(repo, "first")
    (repo / "changed").write_text("x")
    (repo / "gone").unlink()
    git(repo, "mv", "moved", "to")
    (repo / "staged").write_text("x")
    git(repo, "add", "staged")
    (repo / "staged").write_text("xy")
    (repo / "added").touch()
    git(repo, "add", "added")
    (repo / "added").write_text("x")

    assert set(repo_state(repo).changed) == {
        *("M changed", "D gone", "D moved", "A to", "M staged", "AM added")
    }


def test_a_conflict(repo):
    (repo / "a file").write_text("main")
    git(repo, "add", ".")
    commit(repo, "main")
    git(repo, "checkout", "--orphan", "side")
    (repo / "a file").write_text("side")
    git(repo, "add", ".")
    commit(repo, "side")
    with pytest.raises(subprocess.CalledProcessError):
        git(repo, "merge", "--allow-unrelated-histories", "main")

    assert repo_state(repo).changed == ("AA a file",)


def test_seen_from_a_folder_inside(repo):
    (repo / "sub").mkdir()
    (repo / "top").touch()

    assert repo_state(repo / "sub").changed == ("? top",)


def test_at_most_25_changes(repo):
    for number in range(30):
        (repo / f"file-{number:02}").touch()

    state = repo_state(repo)

    assert state.changed == tuple(f"? file-{number:02}" for number in range(25))
    assert state.more_changed == 5


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        (b"two  words", "two  words"),
        (b"a\n# Forged", "a # Forged"),
        (b"a\xffb", "a\ufffdb"),
        (b"-> x", "-> x"),
        (b"\x1b[31mred\x07", "red"),
        ("a\u202eb".encode(), "ab"),
        (f"key-{SECRET}".encode(), f"key-{HIDDEN}"),
        (EMAIL.encode(), ADDRESS),
    ],
)
def test_odd_paths(repo, name, shown):
    (repo / os.fsdecode(name)).touch()
    (repo / "zzz").touch()

    assert repo_state(repo).changed == (f"? {shown}", "? zzz")


def test_a_long_path_is_cut(repo):
    folder = repo / ("a" * 150)
    folder.mkdir()
    (folder / ("b" * 150)).touch()
    git(repo, "add", ".")

    assert repo_state(repo).changed == (f"A {'a' * 150}/…",)


@pytest.mark.parametrize(
    ("subject", "shown"),
    [
        (f"use {SECRET} now", f"use {HIDDEN} now"),
        (f"ask {EMAIL} now", f"ask {ADDRESS} now"),
        ("red \x1b[31mtext\x07 \u202eback", "red text back"),
        ("word " * 100, "word " * 23 + "word…"),
    ],
)
def test_odd_subjects(repo, subject, shown):
    commit(repo, subject)

    (line,) = repo_state(repo).commits

    found = line.partition(" ")[2]
    assert len(found) <= 120
    assert found == shown


def test_odd_branch_and_upstream(repo):
    commit(repo, "first")
    git(repo, "branch", f"their-{EMAIL}")
    git(repo, "checkout", "-b", f"mine-{SECRET}")
    git(repo, "branch", "--set-upstream-to", f"their-{EMAIL}")

    state = repo_state(repo)

    assert state.branch == f"mine-{HIDDEN}"
    assert state.upstream == ADDRESS
    assert (state.ahead, state.behind) == (0, 0)


@pytest.mark.parametrize("name", ["plain", "missing", "nul\0", "file"])
def test_no_repository(home, name):
    (home / "plain").mkdir()
    (home / "file").touch()

    assert repo_state(home / name) is None


def test_a_bare_repository_has_no_state(home):
    git(home, "init", "--bare", "bare")

    assert repo_state(home / "bare") is None


def test_no_git(repo, monkeypatch):
    monkeypatch.setenv("PATH", str(repo))

    assert repo_state(repo) == Unreadable("git is not installed")


@pytest.mark.parametrize("folder", ["repo", "repo/sub"])
def test_a_folder_that_git_refuses(repo, folder):
    (repo / "sub").mkdir()
    (repo / ".git" / "config").write_text("[broken")

    assert repo_state(repo.parent / folder) == Unreadable("git refused the folder")


def test_a_repository_that_git_cannot_read(repo):
    commit(repo, "first")
    (repo / ".git" / "index").write_text("broken")

    state = repo_state(repo)

    assert state == Unreadable("git could not read the repository")


@pytest.mark.parametrize("where", ["home/private", "home"])
def test_files_elsewhere_are_not_named(home, where):
    """Not even those around the repository, which it could claim too."""
    folder = home / "home" / "repo"
    folder.mkdir(parents=True)
    (home / "home" / "private").mkdir()
    (home / where / "secret-plan").touch()
    git(folder, "init")
    git(folder, "config", "core.worktree", str(home / where))

    assert repo_state(folder) == Unreadable("the repository's files are elsewhere")


def test_a_linked_worktree_and_a_link_to_a_folder(home, repo):
    commit(repo, "first")
    git(repo, "worktree", "add", "-b", "side", home / "linked")
    (home / "link").symlink_to(home / "linked")

    assert repo_state(home / "linked").branch == "side"
    assert repo_state(home / "link").branch == "side"


ELSEWHERE = Unreadable("the repository's files are elsewhere")


@pytest.fixture
def private(home):
    """A repository that another folder has nothing to do with."""
    folder = home / "private"
    folder.mkdir()
    git(folder, "init", "-b", "main")
    (folder / "secret-plan").touch()
    git(folder, "add", ".")
    commit(folder, "quarterly numbers")
    git(folder, "worktree", "add", "-b", "side", home / "side")
    return folder


@pytest.fixture
def unpacked(home):
    """A folder as it came out of an archive."""
    folder = home / "unpacked"
    folder.mkdir()
    return folder


@pytest.mark.parametrize("where", ["private/.git", "private/.git/worktrees/side"])
@pytest.mark.parametrize("form", ["file", "relative file", "link"])
def test_a_folder_that_claims_another_repository(private, unpacked, home, where, form):
    if form == "link":
        (unpacked / ".git").symlink_to(home / where)
    else:
        start = ".." if form == "relative file" else home
        (unpacked / ".git").write_text(f"gitdir: {start}/{where}\n")
    (unpacked / "sub").mkdir()

    assert repo_state(unpacked) == repo_state(unpacked / "sub") == ELSEWHERE
    assert repo_state(private).branch == "main"
    assert repo_state(home / "side").branch == "side"


@pytest.mark.parametrize("form", ["folder", "file"])
def test_a_folder_that_claims_the_history_of_another_repository(
    private, unpacked, form
):
    own = unpacked / (".git" if form == "folder" else "own")
    own.mkdir()
    (own / "HEAD").write_text("ref: refs/heads/main\n")
    (own / "commondir").write_text(f"{private}/.git\n")
    (own / "gitdir").write_text(f"{unpacked}/.git\n")
    if form == "file":
        (unpacked / ".git").write_text("gitdir: own\n")

    assert repo_state(unpacked) == ELSEWHERE


def test_a_worktree_with_relative_paths(home, repo):
    """As newer versions of git can write them."""
    commit(repo, "first")
    git(repo, "worktree", "add", "-b", "side", home / "linked")
    (home / "linked" / ".git").write_text("gitdir: ../repo/.git/worktrees/linked\n")
    (repo / ".git/worktrees/linked/gitdir").write_text("../../../../linked/.git\n")

    assert repo_state(home / "linked").branch == "side"


def test_a_worktree_that_was_moved_by_hand_is_elsewhere(home, repo):
    commit(repo, "first")
    git(repo, "worktree", "add", "-b", "side", home / "linked")
    (home / "linked").rename(home / "moved")

    assert repo_state(home / "moved") == ELSEWHERE


@pytest.mark.parametrize("name", ["side", "part"])
def test_a_link_to_the_file_of_a_worktree_or_a_submodule(
    private, repo, unpacked, home, name
):
    commit(repo, "first")
    allowed = ("-c", "protocol.file.allow=always")
    git(private, *allowed, "submodule", "add", repo, home / "private/part")
    folder = {"side": home / "side", "part": private / "part"}[name]
    assert isinstance(repo_state(folder), RepoState)
    (unpacked / ".git").symlink_to(folder / ".git")

    assert repo_state(unpacked) == ELSEWHERE


BORROWS = Unreadable("it uses another repository's objects")


def copied(source, target):
    """The folder with a .git of its own, that is a copy."""
    shutil.copytree(source / ".git", target / ".git", symlinks=True)


@pytest.mark.parametrize(
    "name", ["objects", "refs", "HEAD", "index", "logs", "config", "packed-refs"]
)
def test_a_part_of_the_repository_that_is_a_link_out_of_it(private, unpacked, name):
    git(private, "pack-refs", "--all")
    copied(private, unpacked)
    assert isinstance(repo_state(unpacked), RepoState)
    part = unpacked / ".git" / name
    shutil.rmtree(part) if part.is_dir() else part.unlink()
    part.symlink_to(private / ".git" / name)

    assert repo_state(unpacked) == ELSEWHERE


@pytest.mark.parametrize("folder", ["objects", "refs"])
def test_a_link_right_under_the_objects_or_refs(private, unpacked, folder):
    copied(private, unpacked)
    part = next(each for each in (unpacked / ".git" / folder).iterdir())
    shutil.rmtree(part)
    part.symlink_to(private / ".git" / folder / part.name)

    assert repo_state(unpacked) == ELSEWHERE


def test_links_within_the_repository_are_no_reason(repo):
    commit(repo, "first")
    (repo / ".git/objects").rename(repo / ".git/kept")
    (repo / ".git/objects").symlink_to("kept")

    assert repo_state(repo).branch == "main"


@pytest.mark.parametrize("name", ["objects", "refs"])
def test_a_worktree_of_a_repository_with_a_link_out_of_it(private, repo, home, name):
    commit(repo, "first")
    git(repo, "worktree", "add", "-b", "other", home / "linked")
    part = repo / ".git" / name
    shutil.rmtree(part)
    part.symlink_to(private / ".git" / name)

    assert repo_state(home / "linked") == ELSEWHERE


def test_a_worktree_with_an_index_elsewhere(private, repo, home):
    commit(repo, "first")
    git(repo, "worktree", "add", "-b", "other", home / "linked")
    index = repo / ".git/worktrees/linked/index"
    index.unlink(missing_ok=True)
    index.symlink_to(private / ".git/index")

    assert repo_state(home / "linked") == ELSEWHERE


def lend(folder, *lines):
    """Let the repository look for objects in these folders too."""
    file = folder / ".git/objects/info/alternates"
    file.parent.mkdir(exist_ok=True)
    file.write_text("".join(f"{line}\n" for line in lines))
    return file


@pytest.mark.parametrize("form", ["{}", "../../../{}", '"{}"'])
def test_objects_of_another_repository(private, unpacked, home, form):
    git(unpacked, "init", "-b", "main")
    commit(private, "last")
    made = (private / ".git/refs/heads/main").read_text()
    (unpacked / ".git/refs/heads/main").write_text(made)
    where = private / ".git/objects"
    where = where.relative_to(home) if form.startswith("..") else where
    lend(unpacked, "# a note", form.format(where))

    assert repo_state(unpacked) == BORROWS


def test_a_worktree_of_a_repository_that_borrows(private, repo, home):
    commit(repo, "first")
    git(repo, "worktree", "add", "-b", "other", home / "linked")
    lend(repo, private / ".git/objects")

    assert repo_state(home / "linked") == repo_state(repo) == BORROWS


@pytest.mark.parametrize("name", ["alternates", "http-alternates"])
@pytest.mark.parametrize("line", ["# only a note", "../../inner/.git/objects", "x\0"])
def test_any_list_of_other_objects_is_refused(repo, home, name, line):
    """Also of folders within the repository, as git follows them further."""
    commit(repo, "first")
    git(repo, "worktree", "add", "-b", "other", home / "linked")
    list_file = lend(repo)
    list_file = list_file.rename(list_file.with_name(name))
    assert repo_state(repo).branch == "main"  # an empty one lists nothing

    list_file.write_text(line)
    assert repo_state(home / "linked") == repo_state(repo) == BORROWS


@pytest.mark.parametrize("odd", ["pipe", "link", "folder"])
def test_a_list_of_other_objects_that_is_no_file(repo, home, odd):
    commit(repo, "first")
    file = lend(repo)
    file.unlink()
    {
        "pipe": lambda: os.mkfifo(file),
        "link": lambda: file.symlink_to(repo / "missing"),
        "folder": file.mkdir,
    }[odd]()

    assert repo_state(repo) == BORROWS


# Under .git: links that lead out, however deep.
DEEP = ("refs/heads/a/b/c", "refs/tags/x", "objects/pack/x.pack", "objects/info/packs")


@pytest.mark.parametrize("name", [*DEEP, "reftable/x.ref", "refs/remotes"])
@pytest.mark.parametrize("target", ["private/.git/HEAD", "private/.git", "missing"])
@pytest.mark.parametrize("which", ["main", "worktree"])
def test_a_link_at_any_depth(private, repo, home, name, target, which):
    commit(repo, "first")
    git(repo, "worktree", "add", "-b", "other", home / "linked")
    folder = {"main": repo, "worktree": home / "linked"}[which]
    assert isinstance(repo_state(folder), RepoState)
    link = repo / ".git" / name
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(home / target)

    assert repo_state(folder) == ELSEWHERE


def test_a_link_within_the_references_is_no_reason(repo):
    commit(repo, "first")
    (repo / ".git/refs/heads/same").symlink_to("main")

    assert repo_state(repo).branch == "main"


@pytest.mark.parametrize("name", ["refs/heads/x", "objects/pack/x"])
def test_a_link_to_a_folder_that_has_one_out_is_refused(private, repo, name):
    commit(repo, "first")
    (repo / "kept").mkdir()
    (repo / "kept/y").symlink_to(private / ".git/refs/heads")
    (repo / ".git" / name).symlink_to(repo / "kept")

    assert repo_state(repo) == ELSEWHERE


def test_a_folder_of_objects_is_never_a_link(repo):
    commit(repo, "first")
    objects = repo / ".git/objects"
    fan_out = next(each for each in objects.iterdir() if len(each.name) == 2)
    fan_out.rename(repo / "kept")
    fan_out.symlink_to(repo / "kept")

    assert repo_state(repo) == ELSEWHERE


def test_only_so_many_entries_are_looked_at(repo, monkeypatch):
    commit(repo, "first")
    for number in range(30):
        folder = repo / f".git/refs/heads/{number}"
        folder.mkdir()
        for name in range(3):
            (folder / str(name)).write_text("")
    assert isinstance(repo_state(repo), RepoState)

    monkeypatch.setattr(repo_place, "_MAX_ENTRIES", 100)
    assert repo_state(repo) == Unreadable("it has too many files to check")


def test_looking_at_the_entries_ends_in_time(repo, monkeypatch):
    commit(repo, "first")
    real = os.scandir

    def slow(path):
        time.sleep(0.2)
        return real(path)

    def unexpected(*_, **__):
        pytest.fail("git was run after the time was up")

    monkeypatch.setattr(repo_place.os, "scandir", slow)
    monkeypatch.setattr(repo_state_module, "_run_git", unexpected)
    assert repo_state(repo, 0.3) == Unreadable("git did not answer in time")


@pytest.mark.parametrize("value", ["reftable:///x", "/x", "files://../x", "a/b"])
def test_references_that_are_kept_elsewhere(repo, value):
    commit(repo, "first")
    git(repo, "config", "core.repositoryformatversion", "1")
    git(repo, "config", "extensions.refStorage", value)

    assert repo_state(repo) == ELSEWHERE


def test_references_in_a_table(home):
    folder = home / "table"
    folder.mkdir()
    try:
        git(folder, "init", "-b", "main", "--ref-format=reftable")
    except subprocess.CalledProcessError:
        pytest.skip("this git has no tables")
    commit(folder, "first")
    assert repo_state(folder).branch == "main"

    kept = home / "kept"
    (folder / ".git/reftable").rename(kept)
    (folder / ".git/reftable").symlink_to(kept)
    assert repo_state(folder) == ELSEWHERE


def test_git_has_to_use_the_repository_that_was_checked(repo, private, monkeypatch):
    """As when the .git is replaced in between."""
    commit(repo, "first")
    real = repo_state_module.check_repository

    def replaced(root, *others):
        found = real(root, *others)
        (repo / ".git").rename(repo / "before")
        (repo / ".git").write_text(f"gitdir: {private}/.git\n")
        return found

    monkeypatch.setattr(repo_state_module, "check_repository", replaced)
    assert repo_state(repo) == ELSEWHERE


def test_a_bare_repository_in_a_folder_is_not_used(home, repo, unpacked):
    git(unpacked, "init", "--bare", "kept")
    inside = unpacked / "kept"
    git(inside, "config", "core.bare", "false")
    git(inside, "config", "core.worktree", str(unpacked))

    assert repo_state(inside) is None

    commit(repo, "first")
    (repo / "inner").mkdir()
    inside.rename(repo / "inner" / "kept")
    assert isinstance(repo_state(repo / "inner" / "kept"), Unreadable)


def test_a_worktree_of_a_bare_repository(home, repo):
    commit(repo, "first")
    git(home, "clone", "--bare", repo, home / "bare")
    git(home / "bare", "worktree", "add", home / "linked", "main")

    assert repo_state(home / "linked").branch == "main"


def test_nothing_is_written_in_another_repository(private, unpacked):
    """Git itself would note the folder there as a moved worktree after a day."""
    back = private / ".git/worktrees/side/gitdir"
    before = back.read_text()
    os.utime(back, (0, 0))
    (unpacked / ".git").write_text(f"gitdir: {private}/.git/worktrees/side\n")

    assert repo_state(unpacked) == repo_state(unpacked) == ELSEWHERE
    assert back.read_text() == before


def test_a_file_that_git_does_not_take_is_refused(unpacked):
    (unpacked / ".git").write_text("something else")

    assert repo_state(unpacked) == Unreadable("git refused the folder")


def test_a_submodule_and_its_worktree(home, repo):
    commit(repo, "first")
    other = home / "other"
    git(home, "clone", repo, other)
    allowed = ("-c", "protocol.file.allow=always")
    git(repo, *allowed, "submodule", "add", "-b", "main", other, "part")
    assert (repo / "part" / ".git").is_file()
    git(repo / "part", "worktree", "add", "-b", "side", home / "linked")

    assert repo_state(repo / "part").branch == "main"
    assert repo_state(home / "linked").branch == "side"


@pytest.mark.parametrize("content", [None, "", "\0", "x" * 100_000])
def test_a_worktree_of_which_the_way_back_is_no_path(home, repo, content):
    commit(repo, "first")
    git(repo, "worktree", "add", "-b", "side", home / "linked")
    back = repo / ".git/worktrees/linked/gitdir"
    back.unlink()
    if content is None:
        os.mkfifo(back)
    else:
        back.write_text(content)

    assert isinstance(repo_state(home / "linked"), Unreadable)


def test_a_folder_that_no_longer_exists_as_the_current_one(home, monkeypatch):
    gone = home / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()

    assert repo_state(Path("x")) is None


def test_a_relative_folder(repo, monkeypatch):
    monkeypatch.chdir(repo.parent)

    assert repo_state(Path("repo")).branch == "main"


def test_a_git_that_hangs_is_killed(home, repo, monkeypatch, system):
    script = (
        "import subprocess, time\n"
        "child = subprocess.Popen(['sleep', '20'])\n"
        f"with open({str(home / 'part')!r}, 'w') as file:\n"
        "    file.write(f'{os.getpid()} {child.pid}')\n"
        f"os.replace({str(home / 'part')!r}, {str(home / 'pids')!r})\n"
        "time.sleep(20)"
    )
    fake_tool(home, "git", script)
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")
    start = time.monotonic()

    assert repo_state(repo, timeout=0.5) == Unreadable("git did not answer in time")

    assert time.monotonic() - start < 3
    assert_stops(*read_pids(home / "pids"))


def test_the_time_is_for_all_commands_together(home, repo, monkeypatch, system):
    fake_tool(home, "git", f"import time; time.sleep(0.4); print({str(repo)!r})")
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")
    start = time.monotonic()

    assert repo_state(repo, timeout=0.6) == Unreadable("git did not answer in time")

    assert time.monotonic() - start < 1


def test_how_git_is_run(home, repo, monkeypatch, system):
    fake_tool(home, "git", f"sys.stdin.read() or print({str(repo)!r})")
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")
    monkeypatch.setenv("GIT_DIR", "/invented")
    monkeypatch.setenv("GIT_TRACE", "/invented")

    assert isinstance(repo_state(repo), Unreadable)  # as it says too little

    record = json.loads((home / "git.json").read_text())
    args, env = record["args"], record["env"]
    assert "--no-optional-locks" in args
    assert {"core.fsmonitor=false", "core.hooksPath=/dev/null"} <= set(args)
    expected = {"GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "LC_ALL": "C"}
    assert expected.items() <= env.items()
    assert not {"GIT_DIR", "GIT_TRACE"} & set(env)


def _runs(repo, mark):
    """A command for git's configuration that leaves a mark."""
    script = repo.parent / "leave-mark"
    script.write_text(f"#!/bin/sh\ntouch {shlex.quote(str(mark))}\ncat\n")
    script.chmod(0o755)
    return str(script)


@pytest.mark.parametrize(
    "names",
    [
        ("core.fsmonitor",),
        ("filter.odd=name.clean", "filter.odd=name.smudge"),
        ("filter.odd=name.process",),
        ("gpg.program",),
        ("core.pager",),
    ],
)
def test_the_repository_cannot_make_git_run_anything(home, repo, names):
    (repo / "file").write_text("same size")
    (repo / ".gitattributes").write_text("file filter=odd=name\n")
    git(repo, "add", ".")
    commit(repo, "first")
    signed = "tree {0}\nauthor a <a> 1 +0000\ncommitter a <a> 1 +0000\n{1}\n\nsigned\n"
    tree = subprocess.check_output(
        ("git", "-C", repo, "rev-parse", "HEAD^{tree}"), text=True
    ).strip()
    signature = (
        "gpgsig -----BEGIN PGP SIGNATURE-----\n \n x\n -----END PGP SIGNATURE-----"
    )
    made = subprocess.run(
        ("git", "-C", repo, "hash-object", "-t", "commit", "-w", "--stdin"),
        input=signed.format(tree, signature),
        text=True,
        check=True,
        capture_output=True,
    )
    git(repo, "update-ref", "HEAD", made.stdout.strip())
    mark = home / "mark"
    for name in names:
        git(repo, "config", name, _runs(repo, mark))
    git(repo, "config", "filter.odd=name.required", "true")
    git(repo, "config", "log.showSignature", "true")
    (repo / "file").write_text("SAME SIZE")
    mark.unlink(missing_ok=True)

    state = repo_state(repo)

    assert state.changed == ("M file",)
    assert [line.partition(" ")[2] for line in state.commits] == ["signed"]
    assert not mark.exists()


def test_a_repository_inside_cannot_make_git_run_anything(home, repo):
    inside = repo / "inside"
    inside.mkdir()
    git(inside, "init")
    (inside / "file").write_text("same size")
    (inside / ".gitattributes").write_text("file filter=odd\n")
    git(inside, "add", ".")
    commit(inside, "first")
    git(repo, "add", "inside")
    commit(repo, "first")
    mark = home / "mark"
    git(inside, "config", "filter.odd.clean", _runs(repo, mark))
    (inside / "file").write_text("SAME SIZE")

    assert repo_state(repo).changed == ()
    assert not mark.exists()


@pytest.mark.parametrize(
    ("settings", "program"),
    [
        ({"remote.origin.url": "ssh://host.invalid/x"}, "core.sshCommand"),
        # Protocols that git looks up as its own commands, and so as aliases
        ({"remote.origin.url": "::x"}, "alias.remote-"),
        ({"remote.origin.url": "x", "remote.origin.vcs": ""}, "alias.remote-"),
        ({"remote.origin.url": "x", "remote.origin.vcs": "none"}, "alias.remote-none"),
    ],
)
def test_an_older_git_cannot_be_made_to_fetch(
    home, repo, monkeypatch, settings, program, system
):
    """One that does not know the variable against fetching what is missing."""
    (repo / "file").touch()
    git(repo, "add", ".")
    commit(repo, "first")
    tree = subprocess.check_output(
        ("git", "-C", repo, "rev-parse", "HEAD^{tree}"), text=True
    ).strip()
    (repo / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    mark = home / "mark"
    for name, value in {
        "core.repositoryFormatVersion": "1",
        "extensions.partialClone": "origin",
        "remote.origin.promisor": "true",
        program: "!" * program.startswith("alias") + _runs(repo, mark),
        **settings,
    }.items():
        git(repo, "config", name, value)
    older = home / "bin" / "git"
    older.parent.mkdir()
    real = shlex.quote(shutil.which("git"))
    older.write_text(f'#!/bin/sh\nunset GIT_NO_LAZY_FETCH\nexec {real} "$@"\n')
    older.chmod(0o755)
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")

    assert isinstance(repo_state(repo), Unreadable)
    assert not mark.exists()


def test_a_huge_subject_is_not_held(home, repo):
    message = home / "message"
    message.write_text("word " * 4_000_000)
    git(repo, "commit", "--allow-empty", "-F", message)
    commit(repo, "short")

    tracemalloc.start()
    commits = repo_state(repo).commits
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()

    assert [len(line) <= 128 for line in commits] == [True, True]
    assert commits[0].endswith(" short")
    assert commits[1].endswith("word…")
    assert peak < 2_000_000


def test_very_many_changes_are_counted(home, repo, monkeypatch, system):
    """More than what other commands may print."""
    name = " word" * 48
    script = (
        "if 'rev-parse' in sys.argv:\n"
        f"    print({str(repo)!r} + '/.git' * ('--absolute-git-dir' in sys.argv))\n"
        "if 'config' in sys.argv and '--file' in sys.argv:\n"
        "    sys.exit(1)\n"
        "if 'log' in sys.argv:\n"
        "    print('abc1234\\tfirst', end='')\n"
        "if 'status' in sys.argv:\n"
        "    print('# branch.oid abc', '# branch.head main', sep='\\0', end='\\0')\n"
        f"    print(*(f'? {{n:05}}{name}' for n in range(45_000)), sep='\\0', end='\\0')"
    )
    fake_tool(home, "git", script)
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")

    state = repo_state(repo)

    assert (state.branch, state.commits) == ("main", ("abc1234 first",))
    assert [line[:7] for line in state.changed] == [f"? {n:05}" for n in range(25)]
    assert state.more_changed == 45_000 - 25


def test_far_too_much_output_is_not_held(home, repo, monkeypatch, system):
    script = (
        "if '--file' in sys.argv: sys.exit(1)\n"
        f"print({str(repo)!r} + '/.git' * ('--absolute-git-dir' in sys.argv), flush=True)\n"
        "while 'rev-parse' not in sys.argv: print('x' * 99999)"
    )
    fake_tool(home, "git", script)
    monkeypatch.setenv("PATH", f"{home / 'bin'}:{system}")
    start = time.monotonic()

    assert repo_state(repo) == Unreadable("git could not read the repository")

    assert time.monotonic() - start < 3


def test_short_names_of_commits(repo):
    commit(repo, "first")
    git(repo, "config", "core.abbrev", "40")

    (line,) = repo_state(repo).commits

    assert len(line.split()[0]) == 7


def test_configuration_does_not_change_what_is_read(repo):
    (repo / "old").write_text("text\n" * 9)
    git(repo, "add", ".")
    commit(repo, "first")
    git(repo, "mv", "old", "new")
    (repo / "extra").touch()
    git(repo, "config", "status.showUntrackedFiles", "no")
    git(repo, "config", "status.renames", "copies")
    git(repo, "config", "color.ui", "always")

    assert set(repo_state(repo).changed) == {"D old", "A new", "? extra"}


def test_nothing_is_written_in_the_repository(repo):
    (repo / "file").write_text("x")
    git(repo, "add", ".")
    commit(repo, "first")
    os.utime(repo / "file", (1, 1))
    index = repo / ".git" / "index"
    before = index.read_bytes()

    repo_state(repo)

    assert index.read_bytes() == before
