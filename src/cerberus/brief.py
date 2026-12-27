"""The brief that another tool starts from, made without a model.

What it quotes is untrusted. None of it can pass for the brief's own structure
or for a brief marker.
"""

import re
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from cerberus.conversation import Call, Conversation, Turn
from cerberus.models import Label, Tool
from cerberus.output import one_line, without_controls
from cerberus.redact import ADDRESS, HIDDEN, cut, redact, shorten
from cerberus.repo_state import RepoState

BUDGET = 32_000  # characters of a brief's text
_MAX_FILES = 40
_MAX_FAILURES = 8
_MAX_FOLDER_NAME = 100
_LEAST_SUMMARY = 100  # less than this says nothing
_TAB_WIDTH = 4

_TOOLS = {Tool.CLAUDE: "a Claude", Tool.CODEX: "a Codex", Tool.AGY: "an agy"}
_SPEAKERS = {"user": "**You:**", "assistant": "**Assistant:**"}
_MARKER_START = "<!-- cerberus-brief"
_HOME_FOLDER = re.compile(r"(?:(?:/var)?/(?:home|Users)/[^/]+|/root)(?=/|$)")
_NO_GOAL = "Not stated: the session has no message from you."
_TRUST = "Trust this over the conversation above: it was read when the brief was made."
_NEXT_STEP = (
    "Not stated. Read the end of the conversation and check the repository, then say"
    " what you take the goal and the next step to be before changing anything."
)

# Gives a section in at most so many characters, or as short as it can be. It is
# empty if there is nothing to show.
_Fit = Callable[[int], str]
_NO_LIMIT = 10**9


@dataclass(frozen=True)
class Brief:
    text: str  # Markdown, without the marker line
    kind: str  # "basic"
    hidden: int  # replacements made by redaction, in all that went in
    shortened: bool  # whether something was left out to fit


def basic_brief(
    conversation: Conversation,
    repo: RepoState | None,
    label: Label,
    budget: int = BUDGET,
) -> Brief:
    """Goal, Repository state and Next step are never cut, so a budget that is
    too small for those is exceeded."""
    folder, hidden = _folder(conversation.cwd)
    goal = next((turn for turn in conversation.turns if turn.role == "user"), None)
    start = (
        "# Handoff brief\n\n"
        f"From {_TOOLS[conversation.tool]} session labelled {label.value}{folder}.\n"
    )
    goal_text = _section("Goal", _quoted(goal.text) if goal else _NO_GOAL)
    end = _section("Repository state", f"{_TRUST}\n{_repo_lines(repo)}")
    end += "\n" + _section("Next step", _NEXT_STEP)
    middle, shortened = _fitted(
        (
            _summary(conversation.summary),
            _recent([turn for turn in conversation.turns if turn is not goal]),
            _files(conversation),
            _failures(conversation.calls),
        ),
        budget - len(f"{start}\n{goal_text}\n{end}"),
    )
    text = "\n".join((start, goal_text, *middle, end))
    hidden += conversation.hidden + _hidden_in(repo)
    return Brief(text, "basic", hidden, shortened)


def _fitted(sections: tuple[_Fit, ...], room: int) -> tuple[list[str], bool]:
    """The sections that have something to show, each with a line break more.

    The second is shortened first, then those after it, and the first last.
    """
    whole = [fit(_NO_LIMIT) for fit in sections]
    texts = list(whole)
    for index in (*range(1, len(sections)), 0):
        excess = sum(len(text) + 1 for text in texts if text) - room
        if excess <= 0:
            break
        if texts[index]:
            texts[index] = sections[index](len(texts[index]) - excess)
    return [text for text in texts if text], texts != whole


def _section(heading: str, body: str) -> str:
    return f"## {heading}\n{body}\n"


def _left_out(heading: str, note: str, body: str) -> str:
    return _section(heading, f"({note})\n\n{body}" if body else f"({note})")


# Untrusted text


def _unmarked(text: str) -> str:
    """Without a brief marker, which could change a session's label."""
    return text.replace(_MARKER_START, _MARKER_START.replace("<!--", "<!-"))


def _quoted(text: str) -> str:
    lines = text.replace("\r\n", "\n").expandtabs(_TAB_WIDTH).split("\n")
    return "\n".join(f"> {_unmarked(without_controls(line))}" for line in lines)


def _plain(text: str) -> str:
    return _unmarked(one_line(text))


def _code(text: str) -> str:
    """A code span that no backtick in the text can end."""
    text = _plain(text)
    longest = max((len(run) for run in re.findall("`+", text)), default=0)
    fence = "`" * (longest + 1)
    space = " " if longest else ""
    return f"{fence}{space}{text}{space}{fence}"


# What stands in each section


def _folder(cwd: Path | None) -> tuple[str, int]:
    """Words for the folder's last part, and how much was hidden in it."""
    if cwd is None or not cwd.name:
        return "", 0
    if _HOME_FOLDER.fullmatch(str(cwd)):  # its last part is the user's name
        return ", in the home folder", 0
    name = shorten(cwd.name, _MAX_FOLDER_NAME)
    return f", in the folder {_code(name.text)}", name.hidden


def _summary(summary: str | None) -> _Fit:
    heading = "Summary so far"

    def shortened(limit: int) -> str:
        body = _quoted(cut(summary, limit)[0])
        return _left_out(heading, "the rest of the summary left out", body)

    def fit(room: int) -> str:
        if not summary:
            return ""
        text = _section(heading, _quoted(summary))
        if len(text) <= room:
            return text
        limits = range(_LEAST_SUMMARY, len(summary))
        fitting = bisect_left(limits, True, key=lambda n: len(shortened(n)) > room)
        if fitting == 0:
            return _left_out(heading, "the summary left out", "")
        return shortened(limits[fitting - 1])

    return fit


def _entries(
    heading: str,
    newest_first: list[str],
    note: str,
    *,
    between: str = "\n",
    show_oldest_first: bool = True,
) -> _Fit:
    """A section of entries, of which the oldest are left out first."""
    order = -1 if show_oldest_first else 1

    def fit(room: int) -> str:
        if not newest_first:
            return ""
        text = _section(heading, between.join(newest_first[::order]))
        if len(text) <= room:
            return text
        room -= len(_left_out(heading, note, "")) + len("\n\n")
        kept = 0
        for entry in newest_first:
            room -= len(entry) + (len(between) if kept else 0)
            if room < 0:
                break
            kept += 1
        return _left_out(heading, note, between.join(newest_first[:kept][::order]))

    return fit


def _recent(turns: list[Turn]) -> _Fit:
    entries = [f"{_SPEAKERS[turn.role]}\n{_quoted(turn.text)}" for turn in turns]
    note = "earlier turns left out"
    return _entries("Recent conversation", entries[::-1], note, between="\n\n")


def _files(conversation: Conversation) -> _Fit:
    # Redacted like the paths, or they would not start with it.
    folder = redact(str(conversation.cwd))[0] if conversation.cwd else ""
    paths = dict.fromkeys(
        _short_path(path, folder)
        for call in reversed(conversation.calls)
        for path in call.paths
    )
    lines = [f"- {_code(path)}" for path in list(paths)[:_MAX_FILES]]
    note = "older files left out"
    return _entries("Files touched", lines, note, show_oldest_first=False)


def _short_path(path: str, folder: str) -> str:
    """From the session's folder if it is in there, and without the user's name."""
    if path == folder:
        return "."
    if folder and path.startswith(f"{folder.rstrip('/')}/"):
        return path[len(folder.rstrip("/")) + 1 :]
    return _HOME_FOLDER.sub("~", path, count=1) if path.startswith("/") else path


def _failures(calls: tuple[Call, ...]) -> _Fit:
    failed = [call for call in reversed(calls) if call.failed][:_MAX_FAILURES]
    lines = [
        f"- {_code(call.what or call.tool)}"
        + (f" — {_plain(call.error)}" if call.error else "")
        for call in failed
    ]
    return _entries("Recent failures", lines, "older failures left out")


def _repo_lines(repo: RepoState | None) -> str:
    if repo is None:
        return "No git repository here."
    changed = [*map(_code, repo.changed)]
    if repo.more_changed:
        changed.append(f"and {repo.more_changed} more")
    return "\n".join(
        (
            f"- {_branch(repo)}",
            _nested("Changed", changed, "nothing"),
            _nested("Last commits", [*map(_code, repo.commits)], "none"),
        )
    )


def _branch(repo: RepoState) -> str:
    if repo.branch is None:
        return "No branch: the head is detached"
    branch = f"Branch {_code(repo.branch)}"
    if repo.upstream is None:
        return f"{branch}, which follows no other"
    upstream = _code(repo.upstream)
    if repo.ahead is None or repo.behind is None:
        return f"{branch}, which follows {upstream}"
    return f"{branch}, {repo.ahead} ahead and {repo.behind} behind {upstream}"


def _nested(name: str, items: list[str], none: str) -> str:
    if not items:
        return f"- {name}: {none}"
    return "\n".join((f"- {name}:", *(f"  - {item}" for item in items)))


def _hidden_in(repo: RepoState | None) -> int:
    """What was replaced in its texts, which say so only by what stands there."""
    if repo is None:
        return 0
    texts = (repo.branch or "", repo.upstream or "", *repo.changed, *repo.commits)
    return sum(text.count(mark) for text in texts for mark in (HIDDEN, ADDRESS))
