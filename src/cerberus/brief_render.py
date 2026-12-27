"""Sections of a brief from text that is not trusted, such as a model's answer.

Only plain content is taken from it: Cerberus writes every heading, item marker
and fence itself, so nothing in the text can be structure of the brief.
"""

import re
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from itertools import groupby

_HEADING = "## "
_LEAST_FENCE = 3  # backticks
_SPACE = re.compile(r"[^\S\n]")
_CODE_EDGE = re.compile(r"(?:`{3,}|~{3,})(.*)", re.DOTALL)
_LANGUAGE = re.compile(r"[A-Za-z0-9_+-]{1,20}")
_ITEM = re.compile(r"(?:[-*+]|[0-9]+[.)]) +")
# What can start a block, or underline the line before as a heading.
_STARTS_BLOCK = re.compile(r"[#>`~=\-+*_|\\]|[0-9]+[.)]")
_BACKTICKS = re.compile("`+")
_OWN_FENCE = re.compile(r"(`{3,})[A-Za-z0-9_+-]*")


@dataclass(frozen=True)
class _Code:
    language: str
    lines: tuple[str, ...]  # as they came


@dataclass(frozen=True)
class _Item:
    text: str


@dataclass(frozen=True)
class _Text:
    text: str  # empty for a blank line


_Block = _Code | _Item | _Text
_BLANK = _Text("")


# Reading


def read_sections(text: str, names: Collection[str]) -> list[tuple[str, list[str]]]:
    """The lines below each `## NAME`, as they come. What is before the first is
    left out, and any other heading is a line like the rest."""
    found: list[tuple[str, list[str]]] = []
    for line in text.split("\n"):
        name = line.removeprefix(_HEADING).rstrip(" ")
        if line.startswith(_HEADING) and name in names:
            found.append((name, []))
        elif found:
            found[-1][1].append(line)
    return found


def _stripped(line: str) -> str:
    return _SPACE.sub(" ", line).strip(" ")


def _blocks(lines: list[str]) -> Iterator[_Block]:
    """What each line is. A block of code ends with the section if not before."""
    rest = iter(lines)
    for line in rest:
        text = _stripped(line)
        if edge := _CODE_EDGE.match(text):
            yield _code(edge[1].strip(" "), tuple(_up_to_edge(rest)))
        elif marker := _ITEM.match(text):
            yield _Item(text[marker.end() :])
        else:
            yield _Text(text)


def _code(language: str, lines: tuple[str, ...]) -> _Block:
    if not any(map(_stripped, lines)):
        return _BLANK
    return _Code(language if _LANGUAGE.fullmatch(language) else "", lines)


def _up_to_edge(rest: Iterator[str]) -> Iterator[str]:
    """The lines of a block of code. The one that ends it is read too."""
    for line in rest:
        if _CODE_EDGE.match(_stripped(line)):
            return
        yield line


# Writing


def _escaped(text: str) -> str:
    text = text.replace("<", "&lt;")
    return f"\\{text}" if _STARTS_BLOCK.match(text) else text


def _fenced(code: _Code) -> str:
    runs = _BACKTICKS.findall("\n".join(code.lines))
    fence = "`" * max(_LEAST_FENCE, max(map(len, runs), default=0) + 1)
    return "\n".join((f"{fence}{code.language}", *code.lines, fence))


def _written(block: _Block) -> str:
    match block:
        case _Code():
            return _fenced(block)
        case _Item(text):
            return f"- {_escaped(text)}"
        case _Text(text):
            return _escaped(text)


def render_body(lines: list[str]) -> str:
    """The lines of a section as Cerberus writes them. Empty if all are blank."""
    written: list[str] = []
    for is_blank, blocks in groupby(_blocks(lines), key=lambda each: each == _BLANK):
        written += [""] if is_blank else map(_written, blocks)
    return "\n".join(written).strip("\n")


def render_section(name: str, body: str) -> str:
    return f"{_HEADING}{name}\n{body}\n"


# Checking


def headings(text: str) -> list[str] | None:
    """The lines that start with # outside the fences that Cerberus writes. None
    if there is another fence, or one that is not closed."""
    found, fence = [], ""
    for line in text.split("\n"):
        if fence:
            fence = "" if line == fence else fence
        elif opened := _OWN_FENCE.fullmatch(line):
            fence = opened[1]
        elif line.startswith(("```", "~~~")):
            return None
        elif line.startswith("#"):
            found.append(line)
    return None if fence else found
