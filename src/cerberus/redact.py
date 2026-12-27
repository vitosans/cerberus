"""Replacing what looks like a secret or an email address in text.

This knows common shapes only, so a secret in another shape is missed.

Patterns run on untrusted text of many megabytes. So that none backtracks badly,
each has a start that cannot recur within what it repeats, or a bounded repeat.
"""

import re

HIDDEN = "[redacted]"
ADDRESS = "[address]"

_WORD_SEARCH = 200  # how far back a cut looks for the end of a word

_NOT_HIDDEN = r"(?!\[(?:redacted|address)\])"
# Where a token can begin. An escaped line break, as in JSON, ends in a letter.
_START = r"(?:(?<![A-Za-z0-9])|(?<=\\[nrt]))"

_PRIVATE_KEY = re.compile(
    r"-----BEGIN ([A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?)-----"
    r".*?(?:-----END \1-----|\Z)",
    re.DOTALL,
)

_NAME = (
    r"(?:passw(?:or)?d|pwd|secret|credential|(?:api|access|private)[ _-]?key"
    r"|token(?!s[\"']?[ \t]{0,20}[:=][ \t]{0,20}\d+\b))"  # not a count of tokens
)
_ASSIGNED = re.compile(
    rf"({_NAME}[\w-]{{0,40}}+(?:\\?[\"'`])?\*{{0,2}}[ \t]{{0,20}}+"
    r"(?>=>|:=|==?|:)\*{0,2}+[ \t]{0,20}+)"
    r"(?:(?P<quote>\\?[\"'`])"
    rf"{_NOT_HIDDEN}(?:(?!(?P=quote))(?:\\.|[^\\\n])){{6,}}+"
    # Up to an escaped line break, but with any other backslash.
    rf"|{_NOT_HIDDEN}(?:[^\s\"'`\\]|\\(?![nrt\"'`]){_NOT_HIDDEN}){{6,}}+)",
    re.IGNORECASE,
)

_URL_PASSWORD = re.compile(
    rf"(://[^\s/:@\"'<>]*+:){_NOT_HIDDEN}[^\s/\"'<>]+(?=@)",
)

_JWT = re.compile(
    r"(?:(?<![\w-])|(?<=\\[nrt]))eyJ[\w-]{5,}+\.[\w-]{5,}+\.[\w-]{5,}+(?:\.[\w-]+)*+"
)

_TOKEN = re.compile(
    _START + r"(?:"
    r"sk-(?:ant|proj|svcacct|admin)-[\w-]{16,}+"
    r"|sk-(?:[a-z0-9]{1,10}-){0,2}[A-Za-z0-9_]{16,}+[\w-]*+"
    r"|gh[pousr]_\w{20,}+(?:\.[\w-]{10,}+)*+"
    r"|github_pat_\w{20,}+"
    r"|glpat-[\w-]{16,}+(?:\.[\w-]+)*+"
    r"|xox[abprs]-[\w-]{10,}+"
    r"|A(?:KI|SI)A[A-Z0-9]{16}(?![A-Za-z0-9])"
    r"|AIza[\w-]{35,}+"
    r"|[srp]k_live_[A-Za-z0-9]{10,}+"
    r"|npm_[A-Za-z0-9]{20,}+"
    r"|pypi-[A-Za-z0-9_]{16,}+[\w-]*+"
    r"|hf_[A-Za-z0-9]{20,}+"
    r"|SG\.[\w-]{16,}+\.[\w-]{16,}+"
    r")"
)

_AUTHORIZATION = re.compile(
    r"(authorization(?:\\?[\"'])?[ \t]{0,20}[:=][ \t]{0,20}(?:\\?[\"'])?"
    r"(?:[a-z][\w-]{0,20}[ \t]{1,20})?)[\w.~+/=-]{16,}+",
    re.IGNORECASE,
)
# "Basic" and "token" are also ordinary words, so what follows must look random.
_RANDOM = r"(?=[\w.~+/-]{0,200}(?:[0-9+=]|(?-i:[a-z][A-Z])))"
_SCHEME = re.compile(
    r"\b(bearer[ \t]{1,20})[\w.~+/=-]{16,}+"
    rf"|\b(basic[ \t]{{1,20}}){_RANDOM}[a-z0-9+/]{{16,}}+={{0,2}}(?![\w.-])"
    rf"|\b(token[ \t]{{1,20}}){_RANDOM}[\w.~+=-]{{16,}}+(?!/)",
    re.IGNORECASE,
)

_LOCAL = r"[\w.%+-]"
_AT_HOST = (
    r"@(?!\dx\.)"  # not icon@2x.png
    # A last part starting with a letter, as a version has none. Or host:path.
    r"(?:(?!\d+\.\d+\.)(?:[\w-]++\.)+[^\W\d_][\w-]*+|[\w-]++(?=:[\w~/.]))"
)
# Those run together count as one: the second has no start of its own.
_ADDRESS = re.compile(rf"(?<!{_LOCAL})(?:{_LOCAL}++{_AT_HOST})++")


def _keep(match: re.Match) -> str:
    """The name before a value, and the quotes around it."""
    name = next(group for group in match.groups() if group is not None)
    return name + HIDDEN


def _keep_quote(match: re.Match) -> str:
    return match[1] + (match["quote"] or "") + HIDDEN


# Hints, one of which is in any text that matches, in lower case; then what to
# replace, and with what. The order matters: a value is hidden whole before a
# part of it is recognised.
_RULES = (
    (("private key",), _PRIVATE_KEY, HIDDEN),
    (("passw", "pwd", "secret", "credential", "key", "token"), _ASSIGNED, _keep_quote),
    (("://",), _URL_PASSWORD, _keep),
    (("authorization",), _AUTHORIZATION, _keep),
    (("bearer", "basic", "token"), _SCHEME, _keep),
    (("eyj",), _JWT, HIDDEN),
    (
        (
            *("sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "glpat-"),
            *("xox", "akia", "asia", "aiza", "k_live_", "npm_", "pypi-", "hf_", "sg."),
        ),
        _TOKEN,
        HIDDEN,
    ),
    (("@",), _ADDRESS, ADDRESS),
)


def redact(text: str) -> tuple[str, int]:
    """The text with secrets and addresses replaced, and how many were replaced."""
    lower = text.lower()  # looking for a hint is far faster than a pattern
    total = 0
    for hints, pattern, replacement in _RULES:
        if any(hint in lower for hint in hints):
            text, count = pattern.subn(replacement, text)
            total += count
    return text, total


def cut(text: str, limit: int) -> tuple[str, bool]:
    """At most limit characters, ending in "…" if cut (True then).

    Never leaves part of a word that could be the start of a secret or an address.
    """
    if len(text) <= limit:
        return text, False
    kept = text[: limit - 1]
    if not text[limit - 1].isspace():
        kept = _without_last_word(kept, limit - 1)
    return kept.rstrip() + "…", True


def _without_last_word(text: str, limit: int) -> str:
    """A word too long to drop unnoticed is replaced, if HIDDEN fits."""
    start = len(text)
    while start and not text[start - 1].isspace():
        start -= 1
    if start and len(text) - start < _WORD_SEARCH:
        return text[:start]
    return text[:start] + HIDDEN if start + len(HIDDEN) <= limit else text[:start]
